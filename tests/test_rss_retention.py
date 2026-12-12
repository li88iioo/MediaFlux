"""RSS 保留期清理必须保留未完成核验的交付回执。"""
from __future__ import annotations

import socket
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.modules import download_dispatcher as dispatcher
from app.modules.rss import rss_entry_delivery
from app.repositories.rss import bind_rss_entry_download
from tests.support import assert_present, isolated_test_database


class RSSRetentionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("禁止外联")))
        self.enterContext(patch.object(socket.socket, "connect_ex", side_effect=AssertionError("禁止外联")))
        self.serial = 0

    def receipt(self, backend, *, accepted=True):
        self.serial += 1
        item = dispatcher.DownloadInput("magnet", "Episode", f"magnet:?xt=urn:btih:{self.serial:040x}")
        sid = rss_repo.add_rss_subscription("retention", "https://feed.invalid/rss", download_method=backend)
        eid = int(rss_repo.add_rss_entry_with_media(sid, "Episode", f"guid-{self.serial}")["id"])
        self.assertTrue(rss_repo.claim_rss_entry(eid))
        bind_rss_entry_download(eid, dispatcher.request_key(item), backend)
        rid = int(dispatcher.create_request(item, "", "", origin=f"rss:{sid}")["id"])
        if accepted:
            field = "qb_status" if backend == "qb" else "gy_status"
            download_requests_repo.update_download_request(rid, status="submitted", targets=backend, **{field: "submitted"})
        return rid, eid

    @staticmethod
    def expire(entry_id):
        with db.get_conn() as conn:
            conn.execute("UPDATE rss_entries SET processed_at=datetime('now','-8 days') WHERE id=?", (entry_id,))

    def test_missing_request_accepted_receipt_remains_until_reviewed(self):
        for backend in ("qb", "guangya"):
            with self.subTest(backend=backend):
                rid, eid = self.receipt(backend)
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM download_requests WHERE id=?", (rid,))
                before = dict(assert_present(rss_repo.get_rss_entry(eid)))
                self.assertIsNone(before["download_request_id"])
                self.assertTrue(rss_entry_delivery(before)["review_required"])
                self.expire(eid)
                self.assertEqual(rss_repo.purge_processed_rss_entries(), 0)
                self.assertEqual(rss_entry_delivery(rss_repo.get_rss_entry(eid)), rss_entry_delivery(before))

    def test_bound_failed_and_unknown_deliveries_are_retained(self):
        cases = (("failed", "failed"), ("downloading", "outcome_unknown"),
                 ("manual_review", "manual_review"), ("manual_review", "submitted"))
        for backend in ("qb", "guangya"):
            for root, selected in cases:
                with self.subTest(backend=backend, root=root, selected=selected):
                    rid, eid = self.receipt(backend)
                    field = "qb_status" if backend == "qb" else "gy_status"
                    download_requests_repo.update_download_request(rid, status=root, **{field: selected})
                    self.expire(eid)
                    delivery = rss_entry_delivery(rss_repo.get_rss_entry(eid))
                    self.assertTrue(delivery["failed"] or delivery["review_required"])
                    self.assertEqual(rss_repo.purge_processed_rss_entries(), 0)
                    self.assertIsNotNone(rss_repo.get_rss_entry(eid))
        rid, eid = self.receipt("guangya")
        download_requests_repo.update_download_request(rid, status="completed", gy_status="completed", organize_status="failed")
        self.expire(eid)
        self.assertTrue(rss_entry_delivery(rss_repo.get_rss_entry(eid))["failed"])
        self.assertEqual(rss_repo.purge_processed_rss_entries(), 0)
        self.assertIsNotNone(rss_repo.get_rss_entry(eid))

    def test_v51_upgrade_keeps_manual_decision_with_old_source(self):
        sid = rss_repo.add_rss_subscription("Before", "https://feed.invalid/before")
        manual = int(rss_repo.add_rss_entry_with_media(sid, "Manual", "same")["id"])
        pending = int(rss_repo.add_rss_entry_with_media(sid, "Pending", "pending")["id"])
        rss_repo.update_rss_entries_processed([manual], True)
        self.expire(manual)
        with db.get_conn() as conn:
            conn.execute("DROP TABLE rss_manual_skips")
            conn.execute("ALTER TABLE local_media_operation_steps DROP COLUMN published_identity")
            conn.execute("ALTER TABLE download_requests DROP COLUMN retry_targets")
            conn.execute("DROP INDEX idx_rss_entries_item_guid")
            conn.execute("ALTER TABLE rss_entries DROP COLUMN feed_key")
            conn.execute("CREATE UNIQUE INDEX idx_rss_entries_item_guid ON rss_entries(rss_item_id,guid)")
            conn.execute("PRAGMA user_version=51")
        db.init_db()
        self.assertEqual(rss_repo.purge_processed_rss_entries(), 1)
        rss_repo.update_rss_subscription(sid, {"urls": "https://feed.invalid/after"})
        self.assertEqual(assert_present(rss_repo.get_rss_entry(pending))["status"], "skipped")
        for guid in ("same", "pending"):
            self.assertEqual(rss_repo.add_rss_entry_with_media(sid, "New station", guid)["status"], "pending")
        rss_repo.update_rss_subscription(sid, {"urls": "https://feed.invalid/before"})
        result = rss_repo.add_rss_entry_with_media(sid, "Manual", "same")
        self.assertEqual(result["status"], "duplicate_guid")
        restored = rss_repo.list_rss_entries(sid, order="received_desc").items[0]
        self.assertEqual((restored["title"], restored["status"], restored["processed"]), ("Manual", "skipped", 1))
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_legacy_multi_feed_decision_covers_retained_source_but_not_new_station(self):
        first, second, third = [f"https://feed.invalid/{n}" for n in range(3)]
        sid = rss_repo.add_rss_subscription("Original", first + "\n" + second)
        eid = int(rss_repo.add_rss_entry_with_media(sid, "Old", "shared")["id"])
        rss_repo.update_rss_entries_processed([eid], True)
        old = int(rss_repo.add_rss_entry_with_media(sid, "Cleaned", "expired")["id"])
        rss_repo.update_rss_entries_processed([old], True)
        self.expire(old)
        self.assertEqual(rss_repo.purge_processed_rss_entries(), 1)
        for url in (first, second):
            result = rss_repo.add_rss_entry_with_media(sid, url, "expired", feed_key=rss_repo.feed_key("mikan", url))
            self.assertEqual(result["status"], "duplicate_guid")
            restored = rss_repo.list_rss_entries(sid, order="received_desc").items[0]
            self.assertEqual((restored["title"], restored["status"]), (url, "skipped"))
        rss_repo.update_rss_subscription(sid, {"urls": second + "\n" + third})
        for url, expected in ((second, "skipped"), (third, "pending")):
            result = rss_repo.add_rss_entry_with_media(sid, url, "shared", feed_key=rss_repo.feed_key("mikan", url))
            self.assertEqual(result["id"] is None, expected == "skipped")
            current = rss_repo.list_rss_entries(sid, order="received_desc").items[0]
            self.assertEqual((current["title"], current["status"]), (url, expected))

    def test_retention_distinguishes_automatic_exclusions_and_clears_decisions_on_delete(self):
        sid = rss_repo.add_rss_subscription("Exclusions", "https://feed.invalid/different")
        ids = [int(rss_repo.add_rss_entry_with_media(sid, guid, guid)["id"]) for guid in ("manual", "filtered")]
        rss_repo.update_rss_entries_processed(ids[:1], True)
        with db.get_conn() as conn:
            rss_repo.skip_pending_rss_entries(conn, ids[1:])
        for eid in ids:
            self.expire(eid)
        self.assertEqual(rss_repo.purge_processed_rss_entries(), 2)
        self.assertEqual(rss_repo.add_rss_entry_with_media(sid, "filtered", "filtered")["status"], "pending")
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM rss_manual_skips").fetchone()[0], 1)
        rss_repo.delete_rss_subscription(sid)
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM rss_manual_skips").fetchone()[0], 0)

    def test_healthy_expired_receipt_is_cleaned_but_recent_or_unprocessed_rows_remain(self):
        rid, old = self.receipt("qb")
        download_requests_repo.update_download_request(rid, status="completed", qb_status="completed")
        _, recent = self.receipt("guangya")
        _, no_timestamp = self.receipt("qb")
        sid = int(assert_present(rss_repo.get_rss_entry(recent))["rss_item_id"])
        pending = int(rss_repo.add_rss_entry_with_media(sid, "Pending", "pending")["id"])
        skipped = int(rss_repo.add_rss_entry_with_media(sid, "Skipped", "skipped")["id"])
        self.assertEqual(rss_repo.update_rss_entries_processed([skipped], True), 1)
        for eid in (old, pending, skipped):
            self.expire(eid)
        with db.get_conn() as conn:
            conn.execute("UPDATE rss_entries SET processed_at=NULL WHERE id=?", (no_timestamp,))
        self.assertEqual(rss_repo.purge_processed_rss_entries(), 2)
        self.assertIsNone(rss_repo.get_rss_entry(old))
        self.assertIsNone(rss_repo.get_rss_entry(skipped))
        for eid in (recent, pending, no_timestamp):
            self.assertIsNotNone(rss_repo.get_rss_entry(eid))

    def test_explicitly_skipped_unknown_receipts_can_expire(self):
        for backend in ("qb", "guangya"):
            with self.subTest(backend=backend):
                rid, eid = self.receipt(backend, accepted=False)
                field = "qb_status" if backend == "qb" else "gy_status"
                download_requests_repo.update_download_request(rid, status="manual_review", **{field: "outcome_unknown"})
                rss_repo.record_rss_entry_failure(eid, f"{backend}_outcome_unknown", False, request_id=rid)
                self.assertEqual(rss_repo.update_rss_entries_processed([eid], True), 1)
                row = assert_present(rss_repo.get_rss_entry(eid))
                self.assertEqual(row["status"], "skipped")
                self.assertTrue(rss_entry_delivery(row)["review_required"])
                self.expire(eid)
                self.assertEqual(rss_repo.purge_processed_rss_entries(), 1)
                self.assertIsNone(rss_repo.get_rss_entry(eid))

    def test_cleanup_uses_the_same_local_clock_as_the_processed_receipt(self):
        utc = datetime.now(timezone.utc).replace(tzinfo=None)
        sid = rss_repo.add_rss_subscription("local time", "https://feed.invalid/rss")
        for offset in (8, -8):
            local = utc + timedelta(hours=offset)
            processed = local - timedelta(days=7)
            with self.subTest(offset=offset):
                older, newer = [
                    int(rss_repo.add_rss_entry_with_media(sid, name, f"{offset}-{name}")["id"])
                    for name in ("older", "newer")
                ]
                for eid, age in ((older, -1), (newer, 1)):
                    stamp = (processed + timedelta(hours=age)).isoformat(" ", timespec="seconds")
                    with patch.object(db, "now", return_value=stamp):
                        self.assertEqual(rss_repo.update_rss_entries_processed([eid], True), 1)
                with patch.object(db, "now", return_value=local.isoformat(" ", timespec="seconds")):
                    self.assertEqual(rss_repo.purge_processed_rss_entries(), 1)
                    self.assertEqual(rss_repo.purge_processed_rss_entries(), 0)
                self.assertIsNone(rss_repo.get_rss_entry(older))
                self.assertIsNotNone(rss_repo.get_rss_entry(newer))
