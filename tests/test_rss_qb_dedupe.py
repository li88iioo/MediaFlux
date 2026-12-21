from __future__ import annotations

from tests.support import assert_present

import json
import unittest
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.clients.qbittorrent import TorrentAddResult, TorrentTask
from app.modules.download_dispatcher import normalize_download_url, request_keys
from app.modules.download_tracker import DownloadTracker, _QBTaskIndex
from app.modules.rss import MikanParser, RSSEngine, RSSEntry
from app.modules.rss_subscriptions import apply_change
from tests.support import IsolatedDatabaseTestCase
from tests.support import seed_rss_entry_state


def _clear() -> None:
    with db.get_conn() as conn:
        for table in (
            "download_log",
            "download_request_keys",
            "download_requests",
            "rss_entry_media",
            "rss_entries",
            "rss_items",
        ):
            conn.execute(f"DELETE FROM {table}")


class RSSQBUnifiedDownloadTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        _clear()
        config = {
            "QB_URL": "http://qb.local",
            "QB_USERNAME": "",
            "QB_PASSWORD": "",
            "QB_API_KEY": "",
        }
        self._dispatcher_config = patch(
            "app.modules.download_dispatcher.get",
            side_effect=lambda key, default="": config.get(key, default),
        )
        self._dispatcher_config.start()
        self.addCleanup(self._dispatcher_config.stop)

    @staticmethod
    def _subscription(name: str = "RSS", *, save_path: str = "/downloads") -> int:
        return rss_repo.add_rss_subscription(
            name=name,
            urls="https://example.com/feed.xml",
            download_method="qb",
            qb_save_path=save_path,
        )

    @staticmethod
    def _entry(sub_id: int, guid: str, url: str, *, processed: bool = False) -> int:
        entry_id = rss_repo.add_rss_entry_with_media(
            sub_id,
            f"Episode {guid}",
            guid,
            payload=json.dumps({"torrent_url": url}),
        )["id"]
        assert entry_id is not None
        if processed:
            seed_rss_entry_state(entry_id, "downloaded")
        return entry_id

    @staticmethod
    def _task(infohash: str, *, progress: float = 1.0, state: str = "uploading") -> TorrentTask:
        return TorrentTask(
            hash=infohash,
            name="Episode",
            progress=progress,
            state=state,
            save_path="/downloads",
            content_path="/downloads/Episode.mkv",
            size=1,
            downloaded=1,
            dlspeed=0,
            upspeed=0,
            eta=0,
            ratio=0,
            category="rss",
            added_on=1,
        )

    def test_extracts_infohash_from_magnet_and_torrent_url(self) -> None:
        value = "a" * 40
        self.assertEqual(
            RSSEngine._torrent_infohash(f"magnet:?xt=urn:btih:{value.upper()}"),
            value,
        )
        self.assertEqual(
            RSSEngine._torrent_infohash(
                f"https://mikanani.me/Download/x/{value}.torrent?passkey=secret"
            ),
            value,
        )
        full_v2_hash = "b" * 64
        self.assertEqual(
            RSSEngine._torrent_infohash(f"magnet:?xt=urn:btmh:1220{full_v2_hash}"),
            full_v2_hash[:40],
        )
        self.assertEqual(
            RSSEngine._torrent_infohash("https://example.com/file.torrent"), ""
        )

    def test_identity_hint_cannot_override_non_http_identity(self) -> None:
        from app.modules.download_dispatcher import DownloadInput

        real_hash = "4" * 40
        spoofed_hash = "5" * 40
        item = DownloadInput(
            kind="magnet",
            title="Episode",
            source_value=f"magnet:?xt=urn:btih:{real_hash}",
            identity_hint=f"btih:{spoofed_hash}",
        )

        self.assertEqual(
            request_keys(item),
            request_keys(normalize_download_url(item.source_value)),
        )

    def test_http_torrent_btih_hint_shares_request_identity_with_magnet(self) -> None:
        infohash = "c" * 40
        entry = {
            "title": "Episode",
        }
        item = RSSEngine._download_input(
            entry,
            f"https://mikanani.me/Download/x/{infohash}.torrent?passkey=secret",
        )
        magnet = normalize_download_url(f"magnet:?xt=urn:btih:{infohash}")
        self.assertEqual(request_keys(item)[0], request_keys(magnet)[0])
        self.assertEqual(item.kind, "http")
        self.assertIn("passkey=secret", item.source_value)

    @patch("app.modules.download_dispatcher.close_qbittorrent_client")
    @patch("app.modules.download_dispatcher.QBittorrentClient")
    def test_same_infohash_across_feeds_creates_one_tracked_request(
        self, client_cls, close_client
    ) -> None:
        client = client_cls.return_value
        client.add_torrent_detailed.return_value = TorrentAddResult(True)
        infohash = "d" * 40
        first_sub = self._subscription("first")
        second_sub = self._subscription("second")
        first = self._entry(
            first_sub,
            "first",
            f"https://mikanani.me/Download/a/{infohash}.torrent?token=one",
        )
        second = self._entry(
            second_sub,
            "second",
            f"https://mikanani.me/Download/b/{infohash}.torrent?token=two",
        )

        result = RSSEngine().download_many([first, second])

        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["existing_count"], 1)
        self.assertEqual(result["failure_count"], 0)
        client.add_torrent_detailed.assert_called_once()
        request_id = int((result["succeeded"] + result["existing"])[0]["request_id"])
        self.assertTrue(request_id)
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual(request["origin"], f"rss:{first_sub}")
        self.assertEqual(request["qb_task_id"], infohash)
        self.assertEqual(request["qb_status"], "submitted")
        get_rss_entry_result = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result is not None
        self.assertEqual(get_rss_entry_result["status"], "downloaded")
        get_rss_entry_result_2 = rss_repo.get_rss_entry(second)
        assert get_rss_entry_result_2 is not None
        self.assertEqual(get_rss_entry_result_2["status"], "downloaded")
        logs = download_requests_repo.list_download_logs(source="qb", limit=10)
        self.assertEqual(len(logs), 2)
        self.assertEqual({int(row["request_id"]) for row in logs}, {request_id})
        self.assertTrue(all("token=" not in str(row["path"] or "") for row in logs))
        close_client.assert_called_once()

    @patch("app.modules.download_dispatcher.close_qbittorrent_client")
    @patch("app.modules.download_dispatcher.QBittorrentClient")
    def test_unknown_qb_outcome_blocks_duplicate_without_second_submission(
        self, client_cls, _close_client
    ) -> None:
        client_cls.return_value.add_torrent_detailed.return_value = TorrentAddResult(
            False, "qb_outcome_unknown", False
        )
        infohash = "e" * 40
        sub_id = self._subscription()
        first = self._entry(sub_id, "first", f"magnet:?xt=urn:btih:{infohash}")
        second = self._entry(sub_id, "second", f"magnet:?xt=urn:btih:{infohash}")
        engine = RSSEngine()

        first_result = engine.download(first)
        second_result = engine.download(second)

        self.assertFalse(first_result["ok"])
        self.assertTrue(first_result["review_required"])
        self.assertFalse(second_result["ok"])
        self.assertTrue(second_result["review_required"])
        client_cls.return_value.add_torrent_detailed.assert_called_once()
        get_rss_entry_result_3 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_3 is not None
        self.assertEqual(get_rss_entry_result_3["failure_code"], "qb_outcome_unknown")
        get_rss_entry_result_4 = rss_repo.get_rss_entry(second)
        assert get_rss_entry_result_4 is not None
        self.assertEqual(get_rss_entry_result_4["failure_code"], "qb_outcome_unknown")

    @patch("app.modules.download_dispatcher.close_qbittorrent_client")
    @patch("app.modules.download_dispatcher.QBittorrentClient")
    def test_known_retryable_failure_allows_a_new_request_attempt(
        self, client_cls, _close_client
    ) -> None:
        client_cls.return_value.add_torrent_detailed.side_effect = (
            TorrentAddResult(False, "qb_rate_limited", True),
            TorrentAddResult(True),
        )
        infohash = "f" * 40
        sub_id = self._subscription()
        first = self._entry(sub_id, "first", f"magnet:?xt=urn:btih:{infohash}")
        second = self._entry(sub_id, "second", f"magnet:?xt=urn:btih:{infohash}")
        engine = RSSEngine()

        first_result = engine.download(first)
        get_rss_entry_result_5 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_5 is not None
        self.assertTrue(get_rss_entry_result_5["failure_retryable"])
        second_result = engine.download(second)

        self.assertFalse(first_result["ok"])
        get_rss_entry_result_6 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_6 is not None
        self.assertEqual(get_rss_entry_result_6["status"], "downloaded")
        get_rss_entry_result_7 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_7 is not None
        self.assertFalse(get_rss_entry_result_7["failure_retryable"])
        self.assertTrue(second_result["ok"])
        self.assertNotEqual(first_result["request_id"], second_result["request_id"])
        self.assertEqual(client_cls.return_value.add_torrent_detailed.call_count, 2)

    @patch("app.modules.download_dispatcher.close_qbittorrent_client")
    @patch("app.modules.download_dispatcher.QBittorrentClient")
    def test_http_torrent_without_identity_is_visible_as_unverified(
        self, client_cls, _close_client
    ) -> None:
        client_cls.return_value.add_torrent_detailed.return_value = TorrentAddResult(True)
        sub_id = self._subscription()
        entry_id = self._entry(
            sub_id, "opaque", "https://example.com/download/file.torrent?token=secret"
        )

        result = RSSEngine().download(entry_id)

        self.assertTrue(result["ok"])
        self.assertTrue(result["unverified"])
        request = download_requests_repo.get_download_request(result["request_id"])
        assert request is not None
        self.assertEqual(request["qb_task_id"], "")
        log = download_requests_repo.list_download_logs(source="qb", limit=1)[0]
        self.assertNotIn("secret", str(log["path"] or ""))

    @patch("app.modules.download_dispatcher.QBittorrentClient")
    def test_reselecting_processed_entry_does_not_resubmit(self, client_cls) -> None:
        infohash = "1" * 40
        sub_id = self._subscription()
        entry_id = self._entry(
            sub_id,
            "processed",
            f"magnet:?xt=urn:btih:{infohash}",
            processed=True,
        )

        result = RSSEngine().download(entry_id)

        self.assertTrue(result["ok"])
        self.assertTrue(result["existing"])
        client_cls.assert_not_called()

    @patch("app.indexers.downloads.submit_download_input")
    def test_processed_entries_preserve_receipt_despite_missing_or_invalid_payload(self, enqueue) -> None:
        payloads = ("{broken-json", "null", "[]", "{}", '{"torrent_url":""}')
        for method in ("qb", "guangya"):
            sub_id = rss_repo.add_rss_subscription(
                name=method, urls="https://example.com/feed.xml", download_method=method,
            )
            for index, payload in enumerate(payloads):
                with self.subTest(method=method, payload=payload):
                    entry_id = self._entry(sub_id, f"processed-{index}", "", processed=True)
                    with db.get_conn() as conn:
                        conn.execute("UPDATE rss_entries SET payload=? WHERE id=?", (payload, entry_id))
                    get_rss_entry_result_9 = rss_repo.get_rss_entry(entry_id)
                    assert get_rss_entry_result_9 is not None
                    before = dict(get_rss_entry_result_9)
                    for _ in range(2):
                        result = RSSEngine().download(entry_id)
                        self.assertTrue(result["ok"])
                        self.assertTrue(result["existing"])
                        self.assertTrue(result["already_processed"])
                        self.assertEqual(result["method"], method)
                    get_rss_entry_result_10 = rss_repo.get_rss_entry(entry_id)
                    assert get_rss_entry_result_10 is not None
                    self.assertEqual(dict(get_rss_entry_result_10), before)
        enqueue.assert_not_called()

    @patch("app.indexers.downloads.submit_download_input")
    def test_unprocessed_bad_payloads_keep_specific_failure_codes(self, enqueue) -> None:
        sub_id = self._subscription()
        for index, (payload, code) in enumerate((
            ("{broken-json", "invalid_payload"), ("null", "invalid_payload"),
            ("[]", "invalid_payload"), ("{}", "missing_torrent_url"),
        )):
            with self.subTest(payload=payload):
                entry_id = self._entry(sub_id, f"invalid-{index}", "")
                with db.get_conn() as conn:
                    conn.execute("UPDATE rss_entries SET payload=? WHERE id=?", (payload, entry_id))
                self.assertFalse(RSSEngine().download(entry_id)["ok"])
                row = rss_repo.get_rss_entry(entry_id)
                assert row is not None
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["failure_code"], code)
        enqueue.assert_not_called()

    @patch.object(DownloadTracker, "_notify_completion")
    @patch.object(DownloadTracker, "_start_local_import")
    def test_local_path_never_overrides_incomplete_qb_api_state(
        self, start_local_import, _notify_completion
    ) -> None:
        infohash = "6" * 40
        from app.modules.download_dispatcher import DownloadInput, create_request

        created = create_request(
            DownloadInput(
                kind="magnet",
                title="Episode",
                source_value=f"magnet:?xt=urn:btih:{infohash}",
            ),
            "",
            "",
            origin="rss:1",
        )
        request_id = int(created["id"])
        download_requests_repo.update_download_request(
            request_id,
            status="submitted",
            targets="qb",
            qb_status="submitted",
            qb_task_id=infohash,
        )
        tracker = DownloadTracker()

        tracker._update_request(
            download_requests_repo.get_download_request(request_id),
            [self._task(infohash, progress=0.99, state="downloading")],
            [],
            qb_available=True,
            gy_available=False,
        )

        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result["qb_status"], "downloading")
        start_local_import.assert_not_called()

    @patch.object(DownloadTracker, "_notify_completion")
    @patch.object(DownloadTracker, "_start_local_import")
    def test_qb_api_state_drives_completion_before_disk_import(
        self, start_local_import, _notify_completion
    ) -> None:
        infohash = "2" * 40
        from app.modules.download_dispatcher import DownloadInput, create_request

        created = create_request(
            DownloadInput(
                kind="magnet",
                title="Episode",
                source_value=f"magnet:?xt=urn:btih:{infohash}",
            ),
            "",
            "",
            origin="rss:1",
        )
        request_id = int(created["id"])
        download_requests_repo.update_download_request(
            request_id,
            status="submitted",
            targets="qb",
            qb_status="submitted",
            qb_task_id=infohash,
        )
        tracker = DownloadTracker()

        tracker._update_request(
            download_requests_repo.get_download_request(request_id),
            _QBTaskIndex([self._task(infohash)], downloader_url="http://qb.local"),
            [],
            qb_available=True,
            gy_available=False,
        )

        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual(request["qb_status"], "completed")
        start_local_import.assert_called_once()
        matched_task = start_local_import.call_args.args[1]
        self.assertEqual(matched_task.content_path, "/downloads/Episode.mkv")

    def test_fresh_database_has_no_legacy_rss_backend_claim_tables(self) -> None:
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('rss_qb_download_claims','rss_guangya_download_claims')"
            ).fetchall()

        self.assertEqual(rows, [])

    def test_stale_rss_submission_becomes_manual_review_without_backend_claims(self) -> None:
        sub_id = self._subscription()
        entry_id = self._entry(
            sub_id, "stale", "magnet:?xt=urn:btih:" + "3" * 40
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE rss_entries SET status='submitting',submitted_at='2000-01-01 00:00:00' "
                "WHERE id=?",
                (entry_id,),
            )

        self.assertEqual(rss_repo.recover_stale_submitting_rss_entries(stale_minutes=15), 1)
        entry = rss_repo.get_rss_entry(entry_id)
        assert entry is not None
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["failure_code"], "submission_outcome_unknown")
        self.assertFalse(entry["failure_retryable"])



    def test_restart_resumes_auto_before_resource_binding(self) -> None:
        self._restart_during_rss_submission("prepare_download_input")

    def test_restart_resumes_auto_after_binding_before_request_creation(self) -> None:
        self._restart_during_rss_submission("create_request")

    def test_restart_resumes_automatic_rss_with_pending_download_request(self) -> None:
        self._restart_during_rss_submission("automatic")

    def test_restart_does_not_turn_manual_rss_submission_into_automatic_delivery(self) -> None:
        self._restart_during_rss_submission("manual")

    def test_restart_does_not_replay_automatic_rss_after_backend_started(self) -> None:
        self._restart_during_rss_submission("backend")

    def test_restart_resumes_unstarted_rss_target_on_a_shared_request(self) -> None:
        self._restart_with_other_backend_already_submitted(completed=False)

    def test_restart_resumes_rss_if_the_other_backend_has_since_completed(self) -> None:
        self._restart_with_other_backend_already_submitted(completed=True)

    def _restart_with_other_backend_already_submitted(self, *, completed: bool) -> None:
        from app.indexers import downloads

        class ProcessStopped(BaseException):
            pass

        infohash = "e" * 40
        url = f"magnet:?xt=urn:btih:{infohash}"
        sid = self._subscription(save_path="/old")
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        resource = RSSEntry(title="Episode", guid="cross-target", torrent_url=url)
        with (
            patch.object(MikanParser, "parse", return_value=[resource]),
            patch("app.modules.download_tracker.get_download_tracker"),
            patch("app.modules.download_dispatcher._submit_guangya", return_value={"ok": True, "task_id": "cloud-1"}) as cloud,
            patch("app.modules.download_dispatcher._submit_qb", return_value={"ok": True, "task_id": infohash}) as backend,
        ):
            manual = downloads.submit_download_input(normalize_download_url(url), "guangya", origin="indexer")
            self.assertTrue(manual["dispatch"]["ok"], manual)
            with patch.object(downloads, "dispatch_missing_targets", side_effect=ProcessStopped), self.assertRaises(ProcessStopped):
                RSSEngine().auto_download(sid)

            stranded = rss_repo.list_rss_entries(sub_id=sid).items[0]
            self.assertEqual((stranded["status"], stranded["download_request_id"], stranded["delivery_backend_status"]),
                             ("submitting", manual["request_id"], ""))
            backend.assert_not_called()

            if completed:
                download_requests_repo.update_download_request(manual["request_id"], status="completed", gy_status="completed")
            db.init_db()
            edited = apply_change("update", {"subscription_id": sid, "qb_save_path": "/new"})
            self.assertTrue(edited["ok"], edited)
            resumed = RSSEngine().auto_download(sid)
            self.assertEqual(resumed["downloaded"], 1, resumed)
            receipt = assert_present(rss_repo.get_rss_entry(stranded["id"]))
            self.assertEqual((receipt["status"], receipt["delivery_backend_status"]), ("downloaded", "submitted"))
            self.assertEqual(receipt["download_request_id"] != manual["request_id"], completed)
            old_request = assert_present(download_requests_repo.get_download_request(manual["request_id"]))
            self.assertEqual(old_request["gy_status"], "completed" if completed else "submitted")
            self.assertEqual(RSSEngine().auto_download(sid)["downloaded"], 0)
            cloud.assert_called_once()
            backend.assert_called_once()
            self.assertEqual(backend.call_args.kwargs["save_path"], "/new")

    def test_automatic_rss_joins_manual_request_found_by_legacy_http_key(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from app.indexers.downloads import submit_download_input

        infohash = "f" * 40
        url = f"https://fixture.invalid/{infohash}.torrent"
        sid = self._subscription()
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        resource = RSSEntry(title="Episode", guid="legacy-key", torrent_url=url)
        legacy_item = normalize_download_url(url)
        self.assertNotEqual(request_keys(legacy_item)[0], request_keys(RSSEngine._download_input({"title": "Episode"}, url))[0])
        entered, release = Event(), Event()

        def submit(*_args, **_kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return {"ok": True, "task_id": infohash}

        with (
            patch.object(MikanParser, "parse", return_value=[resource]),
            patch("app.modules.download_tracker.get_download_tracker"),
            patch("app.modules.download_dispatcher._submit_qb", side_effect=submit) as backend,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            first = pool.submit(submit_download_input, legacy_item, "qb", origin="indexer")
            try:
                self.assertTrue(entered.wait(5))
                auto = RSSEngine().auto_download(sid)
                waiting = rss_repo.list_rss_entries(sub_id=sid).items[0]
                self.assertTrue(RSSEngine().download(waiting["id"])["pending"])
            finally:
                release.set()
            manual = first.result(timeout=5)
            self.assertTrue(manual["dispatch"]["ok"], manual)
            db.init_db()
            receipt = rss_repo.list_rss_entries(sub_id=sid).items[0]
            self.assertEqual((receipt["status"], receipt["download_request_id"]), ("downloaded", manual["request_id"]))
            self.assertEqual((auto["downloaded"], auto.get("pending"), auto["failed"]), (0, 1, 0), auto)
            self.assertEqual(RSSEngine().auto_download(sid)["downloaded"], 0)
            duplicate_sid = self._subscription("After receipt")
            rss_repo.update_rss_subscription(duplicate_sid, {"action": "download"})
            duplicate = RSSEngine().auto_download(duplicate_sid)
            self.assertEqual((duplicate["downloaded"], duplicate["existing"], duplicate["failed"]), (0, 1, 0), duplicate)
            self.assertEqual(rss_repo.list_rss_entries(sub_id=duplicate_sid).items[0]["download_request_id"], manual["request_id"])
            backend.assert_called_once()

    def _restart_during_rss_submission(self, boundary: str) -> None:
        from app.indexers import downloads

        class ProcessStopped(BaseException):
            pass

        infohash = "c" * 40
        resource = RSSEntry(title="Episode", guid="restart", torrent_url=f"magnet:?xt=urn:btih:{infohash}")
        sid = self._subscription(save_path="/old")
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        with (
            patch.object(MikanParser, "parse", return_value=[resource]),
            patch("app.modules.download_tracker.get_download_tracker"),
            patch("app.modules.download_dispatcher._submit_qb", return_value={"ok": True, "task_id": infohash}) as backend,
        ):
            engine = RSSEngine()
            before_request = boundary in {"prepare_download_input", "create_request"}
            if boundary == "backend":
                backend.side_effect = ProcessStopped
                with self.assertRaises(ProcessStopped):
                    engine.auto_download(sid)
                backend.assert_called_once()
                backend.reset_mock(side_effect=True)
            else:
                with patch.object(downloads, boundary if before_request else "dispatch_request", side_effect=ProcessStopped), self.assertRaises(ProcessStopped):
                    if boundary == "manual":
                        engine.refresh(sid)
                        engine.download(rss_repo.list_rss_entries(sub_id=sid).items[0]["id"])
                    else:
                        engine.auto_download(sid)
                backend.assert_not_called()
            stranded = rss_repo.list_rss_entries(sub_id=sid).items[0]
            request_id = stranded["download_request_id"]
            self.assertEqual(stranded["status"], "submitting")
            if before_request:
                self.assertIsNone(request_id)
                self.assertEqual(bool(stranded["download_request_key"]), boundary == "create_request")
            else:
                self.assertIsNotNone(request_id)
                self.assertEqual((stranded["delivery_status"], stranded["delivery_backend_status"]),
                                 ("submitting", "submitting") if boundary == "backend" else ("pending", ""))

            db.init_db()
            edited = apply_change("update", {"subscription_id": sid, "qb_save_path": "/new"})
            self.assertTrue(edited["ok"], edited)
            resumed = RSSEngine().auto_download(sid)
            if boundary in {"manual", "backend"}:
                self.assertEqual(resumed["downloaded"], 0, resumed)
                backend.assert_not_called()
                receipt = assert_present(rss_repo.get_rss_entry(stranded["id"]))
                self.assertEqual(receipt["download_request_id"], request_id)
                if boundary == "backend":
                    self.assertEqual((receipt["status"], receipt["delivery_backend_status"]), ("failed", "manual_review"))
                else:
                    self.assertEqual((receipt["status"], receipt["delivery_status"]), ("submitting", "pending"))
                return
            self.assertEqual(resumed["downloaded"], 1, (resumed, dict(assert_present(rss_repo.get_rss_entry(stranded["id"])))))
            backend.assert_called_once()
            self.assertEqual(backend.call_args.kwargs["save_path"], "/new")
            if before_request:
                request_id = rss_repo.list_rss_entries(sub_id=sid).items[0]["download_request_id"]
                self.assertIsNotNone(request_id)
            duplicate_sid = self._subscription("Same resource", save_path="/other")
            rss_repo.update_rss_subscription(duplicate_sid, {"action": "download"})
            duplicate = RSSEngine().auto_download(duplicate_sid)
            self.assertEqual((duplicate["downloaded"], duplicate["existing"]), (0, 1), duplicate)
            backend.assert_called_once()
            for subscription_id in (sid, duplicate_sid):
                receipt = rss_repo.list_rss_entries(sub_id=subscription_id).items[0]
                self.assertEqual((receipt["status"], receipt["download_request_id"]), ("downloaded", request_id))

    def test_concurrent_duplicate_waits_for_actual_backend_receipt(self) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from app.modules import download_dispatcher as dispatcher

        for backend in ('qb', 'guangya'):
            for outcome in ('accepted', 'rejected', 'unknown'):
                with self.subTest(backend=backend, outcome=outcome):
                    _clear()
                    sid = rss_repo.add_rss_subscription('concurrent', 'https://fixture.invalid/rss', download_method=backend)
                    entries = [self._entry(sid, str(i), 'magnet:?xt=urn:btih:' + 'a' * 40) for i in range(2)]
                    entered, release = threading.Event(), threading.Event()

                    def submit(*_args, **_kwargs):
                        entered.set()
                        if not release.wait(10):
                            raise RuntimeError('fixture timeout')
                        return {'ok': outcome == 'accepted', 'task_id': 'task' if outcome == 'accepted' else '',
                                'outcome_unknown': outcome == 'unknown', 'failure_code': backend + '_rate_limited',
                                'retryable': outcome == 'rejected', 'error': '' if outcome == 'accepted' else 'fixture rejection'}

                    with patch.object(dispatcher, '_submit_qb' if backend == 'qb' else '_submit_guangya', side_effect=submit) as remote, ThreadPoolExecutor(max_workers=1) as pool:
                        first = pool.submit(RSSEngine().download, entries[0])
                        try:
                            self.assertTrue(entered.wait(5))
                            second = RSSEngine().download(entries[1])
                            same_entry = RSSEngine().download(entries[0])
                            get_rss_entry_result_11 = rss_repo.get_rss_entry(entries[1])
                            assert get_rss_entry_result_11 is not None
                            before = dict(get_rss_entry_result_11)
                        finally:
                            release.set()
                        first = first.result()
                    remote.assert_called_once()
                    self.assertTrue(second.get('pending'), second)
                    self.assertTrue(same_entry.get('pending'), same_entry)
                    self.assertFalse(second['ok'])
                    self.assertEqual(second['status'], 'submitting')
                    self.assertEqual((before['status'], before['processed']), ('submitting', 0))
                    self.assertEqual(first['request_id'], second['request_id'])
                    final = [rss_repo.get_rss_entry(entry_id) for entry_id in entries]
                    self.assertEqual([assert_present(row)['status'] for row in final], ['downloaded' if outcome == 'accepted' else 'failed'] * 2)
                    self.assertEqual([assert_present(row)['processed'] for row in final], [int(outcome == 'accepted')] * 2)
                    if outcome != 'accepted':
                        assert final[0] is not None
                        assert final[1] is not None
                        self.assertEqual(final[0]['failure_code'], final[1]['failure_code'])
                        self.assertEqual(final[0]['failure_retryable'], final[1]['failure_retryable'])

    def test_manual_mark_cannot_override_a_submission_in_progress(self) -> None:
        from app.modules import download_dispatcher as dispatcher

        sid = self._subscription()
        entry = self._entry(sid, 'user-mark', 'magnet:?xt=urn:btih:' + 'b' * 40)
        def submit(*_args, **_kwargs):
            self.assertEqual(rss_repo.update_rss_entries_processed([entry], True), 0)
            return {'ok': True, 'task_id': 'b' * 40}
        with patch.object(dispatcher, '_submit_qb', side_effect=submit):
            result = RSSEngine().download(entry)
        self.assertTrue(result['ok'])
        get_rss_entry_result_8 = rss_repo.get_rss_entry(entry)
        assert get_rss_entry_result_8 is not None
        self.assertEqual(get_rss_entry_result_8['status'], 'downloaded')


    def test_failure_feedback_ignores_superseded_request_and_other_backends(self) -> None:
        from app.repositories.rss import bind_rss_entry_download
        from app.modules.download_dispatcher import request_key

        sid = self._subscription()
        url = 'magnet:?xt=urn:btih:' + 'c' * 40
        key = request_key(normalize_download_url(url))
        entries = [self._entry(sid, str(i), url) for i in range(3)]
        old, _ = download_requests_repo.create_download_request(key, 'magnet', source_value=url)
        download_requests_repo.update_download_request(old, status='failed', qb_status='failed')
        new, _ = download_requests_repo.create_download_request(key, 'magnet', source_value=url)
        self.assertNotEqual(old, new)
        for entry_id, backend in zip(entries, ('qb', 'qb', 'guangya')):
            self.assertTrue(rss_repo.claim_rss_entry(entry_id))
            bind_rss_entry_download(entry_id, key, backend)
        rss_repo.record_rss_entry_failure(entries[0], 'qb_rate_limited', True, request_id=old)
        self.assertEqual([assert_present(rss_repo.get_rss_entry(i))['status'] for i in entries], ['submitting'] * 3)
        rss_repo.record_rss_entry_failure(entries[0], 'qb_rate_limited', True, request_id=new)
        self.assertEqual([assert_present(rss_repo.get_rss_entry(i))['status'] for i in entries], ['failed', 'failed', 'submitting'])


    def test_failure_feedback_covers_current_verified_content_aliases(self) -> None:
        from dataclasses import replace
        from app.repositories.rss import bind_rss_entry_download

        item = replace(normalize_download_url('https://fixture.invalid/seed.torrent'),
                       torrent_data=b'd4:infod6:lengthi10485760e4:name9:Movie.mkvee')
        keys = request_keys(item)
        self.assertEqual(len(keys), 2)
        request, _ = download_requests_repo.create_download_request(keys[0], 'http', source_value=item.source_value,
            torrent_data=item.torrent_data, alternate_request_keys=keys[1:])
        sid = self._subscription()
        entries = [self._entry(sid, str(i), item.source_value) for i in range(3)]
        for entry, key, backend in zip(entries, (keys[0], keys[1], keys[1]), ('qb', 'qb', 'guangya')):
            self.assertTrue(rss_repo.claim_rss_entry(entry))
            bind_rss_entry_download(entry, key, backend)
        rss_repo.record_rss_entry_failure(entries[0], 'qb_rate_limited', True, request_id=request)
        self.assertEqual([assert_present(rss_repo.get_rss_entry(i))['status'] for i in entries], ['failed', 'failed', 'submitting'])


    def test_batch_and_confirmed_snapshot_do_not_count_inflight_as_submitted(self) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from app.modules import download_dispatcher as dispatcher

        sid = self._subscription()
        entries = [self._entry(sid, str(i), 'magnet:?xt=urn:btih:' + 'd' * 40) for i in range(4)]
        entered, release = threading.Event(), threading.Event()
        def submit(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('fixture timeout')
            return {'ok': True, 'task_id': 'd' * 40}
        with patch.object(dispatcher, '_submit_qb', side_effect=submit) as remote, ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(RSSEngine().download, entries[0])
            try:
                self.assertTrue(entered.wait(5))
                engine = RSSEngine()
                batch = engine.download_many(entries[1:3])
                snapshot = engine.submit_snapshot(
                    [dict(row) for row in rss_repo.get_pending_rss_snapshot()],
                    {'url': 'http://qb.local', 'default_method': 'qb'},
                    claim=rss_repo.claim_pending_rss_entries,
                )
                self.assertEqual((batch['pending_count'], batch['success_count'], batch['existing_count'], batch['failure_count']), (2, 0, 0, 0))
                self.assertEqual((snapshot['pending'], snapshot['submitted'], snapshot['failed']), (1, 0, 0))
                self.assertFalse(snapshot['ok'])
                self.assertEqual([assert_present(rss_repo.get_rss_entry(i))['status'] for i in entries], ['submitting'] * 4)
            finally:
                release.set()
            self.assertTrue(first.result()['ok'])
        remote.assert_called_once()
        self.assertEqual([assert_present(rss_repo.get_rss_entry(i))['status'] for i in entries], ['downloaded'] * 4)


if __name__ == "__main__":
    unittest.main()
