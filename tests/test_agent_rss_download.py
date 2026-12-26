"""Media Agent 待处理 RSS 条目安全提交的确认、竞态与脱敏回归。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.clients.qbittorrent import QBittorrentClient, TorrentAddResult
from app.modules import rss_delivery
from app.indexers import downloads as indexer_downloads
from app.modules.rss import RSSEngine
from app.modules.rss_subscriptions import RSSSubscriptionError
from tests.support import IsolatedDatabaseTestCase, seed_rss_entry_state


def _clear_rss() -> None:
    with db.get_conn() as conn:
        conn.execute("DELETE FROM download_log")
        conn.execute("DELETE FROM download_request_keys")
        conn.execute("DELETE FROM download_requests")
        conn.execute("DELETE FROM rss_entries")
        conn.execute("DELETE FROM rss_items")



class RssPendingDownloadUnitTests(IsolatedDatabaseTestCase):
    def test_qb_snapshot_has_only_the_unified_public_entrypoint(self):
        self.assertTrue(callable(getattr(RSSEngine, "submit_snapshot", None)))
        self.assertFalse(hasattr(RSSEngine, "submit_pending_qb_snapshot"))
        self.assertFalse(hasattr(RSSEngine, "retry_failed_qb_snapshot"))
        self.assertFalse(hasattr(RSSEngine, "_submit_snapshot"))


    def setUp(self):
        _clear_rss()
        self.runtime = {
            "url": "http://qb.internal:8080",
            "username": "agent-user",
            "password": "QB_SECRET_PASSWORD",
            "api_key": "QB_SECRET_API_KEY",
            "category": "rss-agent",
            "default_save_path": "/private/downloads",
            "default_method": "qb",
            "timeout": 10,
        }
        self.runtime_patcher = patch(
            "app.modules.rss.capture_rss_qb_runtime_config",
            return_value=(self.runtime, ""),
        )
        self.runtime_patcher.start()


    def tearDown(self):
        self.runtime_patcher.stop()


    @staticmethod
    def _subscription(name: str = "Private RSS", method: str = "qb") -> int:
        return rss_repo.add_rss_subscription(
            name=name,
            urls="https://secret.example/rss?passkey=RSS_SECRET",
            download_method=method,
            qb_save_path="/private/subscription/path",
        )


    @staticmethod
    def _entry(sub_id: int, index: int, *, url: bool = True) -> int:
        payload = (
            json.dumps(
                {
                    "torrent_url": f"magnet:?xt=urn:btih:{index:040x}&dn=PRIVATESECRET{index}"
                }
            )
            if url
            else "{}"
        )
        entry_id = rss_repo.add_rss_entry_with_media(
            sub_id, f"Private Episode {index}", f"secret-guid-{index}", payload=payload
        )["id"]
        assert entry_id is not None
        return entry_id


    def test_preview_selects_latest_pending_targets_and_is_sanitized(self):
        qb_sub = self._subscription()
        gy_sub = self._subscription("GuangYa RSS", "guangya")
        ids = [self._entry(qb_sub, index) for index in range(1, 5)]
        self._entry(gy_sub, 90)
        seed_rss_entry_state(ids[0], "downloaded")
        with patch(
            "app.clients.qbittorrent.QBittorrentClient.add_torrent_detailed"
        ) as add, patch("app.modules.download_dispatcher.guangya_download_credential_generation", return_value=31):
            result, _context = rss_delivery.prepare("download", {"limit": 2})
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["selected_count"], 2)
        self.assertTrue(result["data"]["has_more"])
        add.assert_not_called()
        serialized = json.dumps(result, ensure_ascii=False)
        for secret in (
            "Private Episode",
            "secret-guid",
            "SECRET",
            "private/downloads",
            "qb.internal",
            "agent-user",
            "rss-agent",
            "passkey",
        ):
            self.assertNotIn(secret, serialized)


    def test_confirmation_context_freezes_exact_rows_and_returns_aggregate_only(self):
        sub_id = self._subscription()
        first = self._entry(sub_id, 1)
        second = self._entry(sub_id, 2)
        fingerprint = rss_delivery.prepare("download", {"limit": 2})[1]
        self.assertEqual(len(fingerprint), 64)
        raw = {
            "ok": True,
            "conflict": False,
            "requested": 2,
            "claimed": 2,
            "submitted": 1,
            "failed": 1,
            "error": "QB_SECRET /private/path",
        }
        with patch.object(
            RSSEngine, "submit_snapshot", return_value=raw
        ) as submit:
            result = rss_delivery.execute("download", {"limit": 2}, fingerprint)
        expected_rows, runtime = submit.call_args.args
        self.assertEqual([item["id"] for item in expected_rows], [second, first])
        self.assertEqual(runtime, self.runtime)
        self.assertIs(
            submit.call_args.kwargs["claim"], rss_repo.claim_pending_rss_entries
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(
            result["data"],
            {
                "target": "qbittorrent",
                "requested": 2,
                "claimed": 2,
                "submitted": 1,
                "failed": 1,
            },
        )
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("QB_SECRET", serialized)
        self.assertNotIn("/private", serialized)


    def test_cancellation_during_preparation_restores_claims_without_creating_requests(self):
        for operation in ("download", "retry"):
            with self.subTest(operation=operation):
                _clear_rss()
                sid = self._subscription()
                ids = [self._entry(sid, index) for index in (1, 2)]
                if operation == "retry":
                    for entry_id in ids:
                        rss_repo.record_rss_entry_failure(entry_id, "qb_unavailable", True)
                before = {}
                for entry_id in ids:
                    row = rss_repo.get_rss_entry(entry_id)
                    assert row is not None
                    before[entry_id] = dict(row)
                cancelled = False
                prepare = indexer_downloads.prepare_download_input

                def prepare_then_cancel(*args):
                    nonlocal cancelled
                    item = prepare(*args)
                    cancelled = True
                    return item

                def check_cancelled():
                    if cancelled:
                        raise asyncio.CancelledError()

                with patch.object(indexer_downloads, "prepare_download_input", side_effect=prepare_then_cancel), patch.object(
                    QBittorrentClient, "add_torrent_detailed", return_value=TorrentAddResult(True)
                ) as add:
                    result = rss_delivery.execute(operation, {"entry_ids": ids}, check_cancelled=check_cancelled)
                add.assert_not_called()
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(result["data"]["cancelled"], 2)
                self.assertEqual(result["data"]["submitted"], 0)
                self.assertEqual(result["data"]["failed"], 0)
                with db.get_conn() as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0], 0)
                for entry_id in ids:
                    current = rss_repo.get_rss_entry(entry_id)
                    assert current is not None
                    self.assertEqual(dict(current), before[entry_id])

    def test_cancellation_after_login_stops_add_and_releases_current_claim(self):
        for operation in ("download", "retry"):
            with self.subTest(operation=operation):
                _clear_rss()
                sid = self._subscription()
                entry_id = self._entry(sid, 1)
                source_id = None
                if operation == "retry":
                    with patch.object(QBittorrentClient, "add_torrent_detailed", return_value=TorrentAddResult(False, "qb_unavailable", True)):
                        self.assertFalse(rss_delivery.execute("download", {"entry_ids": [entry_id]})["ok"])
                    source = rss_repo.get_rss_entry(entry_id)
                    assert source is not None
                    source_id = source["download_request_id"]
                    self.assertTrue(source_id)
                cancelled = False
                client = QBittorrentClient("http://qb.invalid", username="test", password="test")

                def login(*args, **kwargs):
                    nonlocal cancelled
                    cancelled = True
                    return SimpleNamespace(status_code=200, text="Ok.")

                def check_cancelled():
                    if cancelled:
                        raise asyncio.CancelledError()

                client._session.post = MagicMock(side_effect=login)
                with patch("app.modules.download_dispatcher.QBittorrentClient", return_value=client):
                    result = rss_delivery.execute(operation, {"entry_ids": [entry_id]}, check_cancelled=check_cancelled)
                client._session.post.assert_called_once()
                self.assertTrue(client._session.post.call_args.args[0].endswith("/auth/login"))
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(result["data"]["cancelled"], 1)
                current = rss_repo.get_rss_entry(entry_id)
                assert current is not None
                self.assertEqual(current["status"], "failed" if source_id else "pending")
                self.assertEqual(current["failure_code"], "qb_unavailable" if source_id else "")
                self.assertTrue(current["download_request_id"])
                request = download_requests_repo.get_download_request(current["download_request_id"])
                assert request is not None
                self.assertEqual(request["qb_status"], "failed")
                self.assertEqual(request["status"], "failed")
                if source_id:
                    self.assertNotEqual(current["download_request_id"], source_id)
                    source_request = download_requests_repo.get_download_request(source_id)
                    assert source_request is not None
                    self.assertEqual(source_request["status"], "failed")

    def test_preparation_cancellation_preserves_previous_accepted_item(self):
        sid = self._subscription()
        ids = [self._entry(sid, index) for index in (1, 2, 3)]
        cancelled = False
        prepare = indexer_downloads.prepare_download_input
        preparations = 0

        def prepare_then_cancel(*args):
            nonlocal cancelled, preparations
            item = prepare(*args)
            preparations += 1
            if preparations == 2:
                cancelled = True
            return item

        def check_cancelled():
            if cancelled:
                raise asyncio.CancelledError()

        with patch.object(indexer_downloads, "prepare_download_input", side_effect=prepare_then_cancel), patch.object(
            QBittorrentClient, "add_torrent_detailed", return_value=TorrentAddResult(True)
        ) as add:
            result = rss_delivery.execute("download", {"entry_ids": ids}, check_cancelled=check_cancelled)
        add.assert_called_once()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["submitted"], 1)
        self.assertEqual(result["data"]["cancelled"], 2)
        accepted = rss_repo.get_rss_entry(ids[-1])
        assert accepted is not None
        self.assertEqual(accepted["status"], "downloaded")
        for identifier in ids[:-1]:
            current = rss_repo.get_rss_entry(identifier)
            assert current is not None
            self.assertEqual(current["status"], "pending")

    def test_cancellation_after_request_creation_restores_entry_and_can_resume(self):
        sid = self._subscription()
        entry_id = self._entry(sid, 1)
        cancelled = False
        create = indexer_downloads.create_request

        def create_then_cancel(*args, **kwargs):
            nonlocal cancelled
            result = create(*args, **kwargs)
            cancelled = True
            return result

        def check_cancelled():
            if cancelled:
                raise asyncio.CancelledError()

        with patch.object(indexer_downloads, "create_request", side_effect=create_then_cancel), patch.object(
            QBittorrentClient, "add_torrent_detailed", return_value=TorrentAddResult(True)
        ) as add:
            result = rss_delivery.execute("download", {"entry_ids": [entry_id]}, check_cancelled=check_cancelled)
        add.assert_not_called()
        self.assertEqual(result["status"], "cancelled")
        current = rss_repo.get_rss_entry(entry_id)
        assert current is not None
        self.assertEqual(current["status"], "pending")
        self.assertFalse(current["download_request_id"])
        self.assertFalse(current["download_request_key"])
        with db.get_conn() as conn:
            request = conn.execute("SELECT * FROM download_requests").fetchone()
            assert request is not None
            self.assertEqual(request["status"], "cancelled")
        with patch.object(QBittorrentClient, "add_torrent_detailed", return_value=TorrentAddResult(True)) as resumed:
            self.assertEqual(rss_delivery.execute("download", {"entry_ids": [entry_id]})["status"], "completed")
        resumed.assert_called_once()


    def test_unknown_submission_requires_qb_review_before_retry(self):
        sub_id = self._subscription()
        self._entry(sub_id, 1)
        raw = {
            "ok": False,
            "conflict": False,
            "requested": 1,
            "claimed": 1,
            "submitted": 0,
            "failed": 1,
            "outcome_unknown": 1,
        }
        fingerprint = rss_delivery.prepare("download", {"limit": 1})[1]
        with patch.object(RSSEngine, "submit_snapshot", return_value=raw):
            result = rss_delivery.execute("download", {"limit": 1}, fingerprint)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["data"]["outcome_unknown"], 1)
        self.assertIn("待核对 1", result["summary"])
        assert result["error"] is not None
        self.assertIn("勿直接重试", result["error"])
        self.assertIn("勿直接重复提交", result["suggestions"][0])


    def test_mixed_unknown_submission_reports_all_three_outcomes(self):
        sub_id = self._subscription()
        for index in range(1, 4):
            self._entry(sub_id, index)
        raw = {
            "ok": False,
            "conflict": False,
            "requested": 3,
            "claimed": 3,
            "submitted": 1,
            "failed": 2,
            "outcome_unknown": 1,
        }
        fingerprint = rss_delivery.prepare("download", {"limit": 3})[1]
        with patch.object(RSSEngine, "submit_snapshot", return_value=raw):
            result = rss_delivery.execute("download", {"limit": 3}, fingerprint)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertIn("成功 1", result["summary"])
        self.assertIn("待核对 1", result["summary"])
        self.assertIn("确认失败 1", result["summary"])
        self.assertIn("勿直接重复提交", result["suggestions"][0])


    def test_no_pending_receipt_golden_matrix_preserves_all_three_agent_contracts(self):
        cases = (
            (
                {"requested": 2, "claimed": 2, "submitted": 2, "failed": 0},
                "completed",
                True,
                {
                    "download": "已向 qBittorrent 提交 2 个 RSS 条目",
                    "retry": "已成功重试 2 个 RSS 失败条目",
                    "entry": "已向 qBittorrent 提交 2 个 RSS 条目",
                },
                {},
                {},
            ),
            (
                {"requested": 2, "claimed": 2, "submitted": 1, "failed": 1},
                "partial",
                True,
                {
                    "download": "RSS 条目部分提交完成：成功 1，失败 1",
                    "retry": "RSS 失败条目部分重试完成：成功 1，失败 1",
                    "entry": "RSS 条目部分提交完成：成功 1，失败 1",
                },
                {
                    "download": "RSS 条目提交未全部成功。",
                    "retry": "RSS 失败条目重试未全部成功。",
                    "entry": "RSS 条目提交未全部成功。",
                },
                {
                    "download": ["请在 RSS 订阅页和下载任务页核对失败项。"],
                    "retry": ["请重新诊断 RSS 失败状态后再决定下一步。"],
                    "entry": [],
                },
            ),
            (
                {"requested": 2, "claimed": 2, "submitted": 0, "failed": 2},
                "failed",
                False,
                {
                    "download": "本次 2 个 RSS 条目均未成功提交",
                    "retry": "本次 2 个 RSS 失败条目仍未成功提交",
                    "entry": "本次 2 个 RSS 条目均未成功提交",
                },
                {
                    "download": "RSS 条目提交未全部成功。",
                    "retry": "RSS 失败条目重试未全部成功。",
                    "entry": "RSS 条目提交未全部成功。",
                },
                {
                    "download": ["请在 RSS 订阅页和下载任务页核对失败项。"],
                    "retry": ["请重新诊断 RSS 失败状态后再决定下一步。"],
                    "entry": [],
                },
            ),
            (
                {
                    "requested": 1,
                    "claimed": 1,
                    "submitted": 0,
                    "failed": 1,
                    "outcome_unknown": 1,
                },
                "review_required",
                False,
                {
                    "download": "RSS 条目提交结果：成功 0，待核对 1，确认失败 0",
                    "retry": "RSS 失败条目提交结果：成功 0，待核对 1，确认失败 0",
                    "entry": "RSS 提交结果：成功 0，待核对 1，失败 0",
                },
                {
                    "download": "部分提交结果未知，请先核对 qBittorrent，勿直接重试。",
                    "retry": "部分提交结果未知，请先核对对应下载器，勿直接重试。",
                    "entry": "部分提交结果未知。",
                },
                {
                    "download": ["请先核对 qBittorrent 中是否已存在对应任务，勿直接重复提交。"],
                    "retry": ["请先核对对应下载器中是否已存在对应任务，勿直接重复提交。"],
                    "entry": ["请先在 qBittorrent 中核对待确认任务，勿直接重复提交。"],
                },
            ),
        )
        for kind in ("download", "retry", "entry"):
            for raw, status, ok, summaries, errors, suggestions in cases:
                with self.subTest(kind=kind, raw=raw):
                    result = rss_delivery.submission_result(
                        raw,
                        kind=kind,
                        target="qbittorrent",
                    )
                    expected_data = {
                        "target": "qbittorrent",
                        "requested": raw["requested"],
                        "claimed": raw["claimed"],
                        "submitted": raw["submitted"],
                        "failed": raw["failed"],
                    }
                    if raw.get("outcome_unknown"):
                        expected_data["outcome_unknown"] = raw["outcome_unknown"]
                    self.assertEqual(result["data"], expected_data)
                    self.assertEqual(
                        (result["ok"], result["status"], result["summary"]),
                        (ok, status, summaries[kind]),
                    )
                    expected_error = errors.get(kind, "")
                    expected_suggestions = suggestions.get(kind, [])
                    self.assertEqual(result["error"], expected_error)
                    self.assertEqual(result["suggestions"], expected_suggestions)


    def test_shared_result_builder_preserves_each_entrypoint_conflict_contract(self):
        raw = {"conflict": True, "requested": 3, "claimed": 1}
        for kind, target, summary in (
            ("download", "qbittorrent", "待处理 RSS 条目已变化，本次未提交"),
            ("retry", "both", "可重试 RSS 失败条目已变化，本次未提交"),
        ):
            with self.subTest(kind=kind):
                result = rss_delivery.submission_result(
                    raw,
                    kind=kind,
                    target=target,
                )
                self.assertEqual(
                    result,
                    {
                        "ok": False,
                        "status": "conflict",
                        "summary": summary,
                        "data": {
                            "target": target,
                            "requested": 3,
                            "claimed": 0,
                            "submitted": 0,
                            "failed": 0,
                        },
                                                "error": "请重新预检后再确认。",
                    },
                )
        with self.assertRaises(RSSSubscriptionError) as caught:
            rss_delivery.submission_result(
                raw,
                kind="entry",
                target="qbittorrent",
            )
        self.assertEqual(caught.exception.code, "confirmation_stale")
        self.assertEqual(str(caught.exception), "RSS 条目在提交前发生变化，请重新预检")


    def test_pending_snapshot_is_in_progress_not_completed(self):
        sub_id = self._subscription()
        self._entry(sub_id, 1)
        raw = {
            "ok": False,
            "conflict": False,
            "requested": 1,
            "claimed": 1,
            "submitted": 0,
            "failed": 0,
            "pending": 1,
        }
        fingerprint = rss_delivery.prepare("download", {"limit": 1})[1]
        with patch.object(RSSEngine, "submit_snapshot", return_value=raw):
            result = rss_delivery.execute("download", {"limit": 1}, fingerprint)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "in_progress")
        self.assertEqual(result["data"]["pending"], 1)
        self.assertEqual(result["data"]["claimed"], 1)
        self.assertIn("成功 0，提交中 1，失败 0，待核对 0", result["summary"])
        self.assertEqual(result["error"], "")


    def test_mixed_pending_and_accepted_submission_is_partial(self):
        sub_id = self._subscription()
        for index in range(1, 4):
            self._entry(sub_id, index)
        raw = {
            "ok": False,
            "conflict": False,
            "requested": 3,
            "claimed": 3,
            "submitted": 1,
            "failed": 1,
            "pending": 1,
        }
        fingerprint = rss_delivery.prepare("download", {"limit": 3})[1]
        with patch.object(RSSEngine, "submit_snapshot", return_value=raw):
            result = rss_delivery.execute("download", {"limit": 3}, fingerprint)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["pending"], 1)
        self.assertIn("成功 1，提交中 1，失败 1，待核对 0", result["summary"])


    def test_database_claim_is_all_or_nothing_and_pending_only(self):
        sub_id = self._subscription()
        first = self._entry(sub_id, 1)
        second = self._entry(sub_id, 2)
        rows = rss_repo.get_pending_rss_snapshot(default_method="qb", limit=2)
        expected = [
            {
                "id": int(row["id"]),
                "rss_item_id": int(row["rss_item_id"]),
                "title": str(row["title"] or ""),
                "payload": str(row["payload"] or ""),
                "created_at": str(row["created_at"] or ""),
                "download_method": str(row["download_method"] or ""),
                "qb_save_path": str(row["qb_save_path"] or ""),
            }
            for row in rows
        ]
        with db.get_conn() as conn:
            conn.execute("UPDATE rss_entries SET payload='{}' WHERE id=?", (first,))
        self.assertEqual(rss_repo.claim_pending_rss_entries(expected), [])
        get_rss_entry_result = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result is not None
        self.assertEqual(get_rss_entry_result["status"], "pending")
        get_rss_entry_result_2 = rss_repo.get_rss_entry(second)
        assert get_rss_entry_result_2 is not None
        self.assertEqual(get_rss_entry_result_2["status"], "pending")
        fresh = rss_repo.get_pending_rss_snapshot(default_method="qb", limit=2)
        fresh_expected = [
            {
                "id": int(row["id"]),
                "rss_item_id": int(row["rss_item_id"]),
                "title": str(row["title"] or ""),
                "payload": str(row["payload"] or ""),
                "created_at": str(row["created_at"] or ""),
                "download_method": str(row["download_method"] or ""),
                "qb_save_path": str(row["qb_save_path"] or ""),
            }
            for row in fresh
        ]
        claimed = rss_repo.claim_pending_rss_entries(fresh_expected)
        self.assertEqual(len(claimed), 2)
        get_rss_entry_result_3 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_3 is not None
        self.assertEqual(get_rss_entry_result_3["status"], "submitting")
        get_rss_entry_result_4 = rss_repo.get_rss_entry(second)
        assert get_rss_entry_result_4 is not None
        self.assertEqual(get_rss_entry_result_4["status"], "submitting")
        guangya_sub = self._subscription("GuangYa RSS", "guangya")
        guangya_entry = self._entry(guangya_sub, 90)
        guangya_row = rss_repo.get_rss_entry(guangya_entry)
        assert guangya_row is not None
        forged = [
            {
                "id": int(guangya_row["id"]),
                "rss_item_id": int(guangya_row["rss_item_id"]),
                "title": str(guangya_row["title"] or ""),
                "payload": str(guangya_row["payload"] or ""),
                "created_at": str(guangya_row["created_at"] or ""),
                "download_method": str(guangya_row["download_method"] or ""),
                "qb_save_path": str(guangya_row["qb_save_path"] or ""),
            }
        ]
        forged[0]["download_method"] = "qb"
        self.assertEqual(rss_repo.claim_pending_rss_entries(forged, default_method="qb"), [])
        get_rss_entry_result_5 = rss_repo.get_rss_entry(guangya_entry)
        assert get_rss_entry_result_5 is not None
        self.assertEqual(get_rss_entry_result_5["status"], "pending")


    def test_engine_uses_frozen_config_and_invalid_payload_does_not_stick(self):
        sub_id = self._subscription()
        valid = self._entry(sub_id, 1)
        invalid = self._entry(sub_id, 2, url=False)
        rows = rss_repo.get_pending_rss_snapshot(default_method="qb", limit=2)
        expected = [
            {
                "id": int(row["id"]),
                "rss_item_id": int(row["rss_item_id"]),
                "title": str(row["title"] or ""),
                "payload": str(row["payload"] or ""),
                "created_at": str(row["created_at"] or ""),
                "download_method": str(row["download_method"] or ""),
                "qb_save_path": str(row["qb_save_path"] or ""),
            }
            for row in rows
        ]
        with (
            patch(
                "app.clients.qbittorrent.QBittorrentClient.__init__", return_value=None
            ) as init,
            patch(
                "app.clients.qbittorrent.QBittorrentClient.add_torrent_detailed",
                return_value=TorrentAddResult(True),
            ) as add,
        ):
            result = RSSEngine().submit_snapshot(
                expected, self.runtime, claim=rss_repo.claim_pending_rss_entries
            )
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(result["failed"], 1)
        init.assert_called_once_with(
            url="http://qb.internal:8080",
            username="agent-user",
            password="QB_SECRET_PASSWORD",
            api_key="QB_SECRET_API_KEY",
            timeout=10,
        )
        add.assert_called_once_with(
            urls=f"magnet:?xt=urn:btih:{1:040x}&dn=PRIVATESECRET1",
            save_path="/private/subscription/path",
            category="rss-agent",
            torrents=None,
            track_submission=True,
            can_proceed=None,
        )
        get_rss_entry_result_6 = rss_repo.get_rss_entry(valid)
        assert get_rss_entry_result_6 is not None
        self.assertEqual(get_rss_entry_result_6["status"], "downloaded")
        get_rss_entry_result_7 = rss_repo.get_rss_entry(invalid)
        assert get_rss_entry_result_7 is not None
        self.assertEqual(get_rss_entry_result_7["status"], "failed")
        logs = download_requests_repo.list_download_logs(source="qb", limit=5)
        serialized_logs = json.dumps([dict(row) for row in logs], ensure_ascii=False)
        self.assertNotIn("PRIVATESECRET1", serialized_logs)
        self.assertNotIn("magnet:?", serialized_logs)
        self.assertIn("[magnet]", serialized_logs)


    def test_snapshot_counts_unknown_qb_outcomes_separately(self):
        sub_id = self._subscription()
        entry_id = self._entry(sub_id, 1)
        unique_hash = "b" * 40
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE rss_entries SET payload=? WHERE id=?",
                (
                    json.dumps({"torrent_url": f"magnet:?xt=urn:btih:{unique_hash}"}),
                    entry_id,
                ),
            )
        rows = rss_repo.get_pending_rss_snapshot(default_method="qb", limit=1)
        expected = [
            {
                "id": int(row["id"]),
                "rss_item_id": int(row["rss_item_id"]),
                "title": str(row["title"] or ""),
                "payload": str(row["payload"] or ""),
                "created_at": str(row["created_at"] or ""),
                "download_method": str(row["download_method"] or ""),
                "qb_save_path": str(row["qb_save_path"] or ""),
            }
            for row in rows
        ]
        with patch(
            "app.clients.qbittorrent.QBittorrentClient.add_torrent_detailed",
            return_value=TorrentAddResult(False, "qb_outcome_unknown", False),
        ):
            result = RSSEngine().submit_snapshot(
                expected, self.runtime, claim=rss_repo.claim_pending_rss_entries
            )
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["outcome_unknown"], 1)


    def test_agent_snapshot_dedupes_same_opaque_url_across_entries(self):
        sub_id = self._subscription()
        first = self._entry(sub_id, 1)
        second = self._entry(sub_id, 2)
        opaque_url = "https://example.invalid/download?id=agent-opaque-same"
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE rss_entries SET payload=? WHERE id IN (?,?)",
                (json.dumps({"torrent_url": opaque_url}), first, second),
            )
        rows = rss_repo.get_pending_rss_snapshot(default_method="qb", limit=2)
        expected = [
            {
                "id": int(row["id"]),
                "rss_item_id": int(row["rss_item_id"]),
                "title": str(row["title"] or ""),
                "payload": str(row["payload"] or ""),
                "created_at": str(row["created_at"] or ""),
                "download_method": str(row["download_method"] or ""),
                "qb_save_path": str(row["qb_save_path"] or ""),
            }
            for row in rows
        ]
        with (
            patch(
                "app.clients.qbittorrent.QBittorrentClient.__init__", return_value=None
            ),
            patch(
                "app.clients.qbittorrent.QBittorrentClient.add_torrent_detailed",
                return_value=TorrentAddResult(True),
            ) as add,
        ):
            result = RSSEngine().submit_snapshot(
                expected, self.runtime, claim=rss_repo.claim_pending_rss_entries
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["submitted"], 2)
        self.assertEqual(result["failed"], 0)
        add.assert_called_once()
        get_rss_entry_result_8 = rss_repo.get_rss_entry(first)
        assert get_rss_entry_result_8 is not None
        self.assertEqual(str(get_rss_entry_result_8["status"]), "downloaded")
        get_rss_entry_result_9 = rss_repo.get_rss_entry(second)
        assert get_rss_entry_result_9 is not None
        self.assertEqual(str(get_rss_entry_result_9["status"]), "downloaded")


    def test_standard_download_invalid_payload_converges_to_failed(self):
        sub_id = self._subscription()
        entry_id = self._entry(sub_id, 1)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE rss_entries SET payload='not-json' WHERE id=?", (entry_id,)
            )
        result = RSSEngine().download(entry_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "条目数据无效")
        get_rss_entry_result_10 = rss_repo.get_rss_entry(entry_id)
        assert get_rss_entry_result_10 is not None
        self.assertEqual(get_rss_entry_result_10["status"], "failed")


    def test_qb_add_failure_log_does_not_include_upstream_body_or_private_url(self):
        client = QBittorrentClient("http://qb.internal:8080", api_key="token")
        response = MagicMock(
            status_code=400, text="private passkey=SECRET and magnet:?xt=SECRET"
        )
        client._session.post = MagicMock(return_value=response)
        with patch("app.clients.qbittorrent.logger.warning") as warning:
            self.assertFalse(
                client.add_torrent_detailed(urls="magnet:?xt=urn:btih:PRIVATESECRET").ok
            )
        warning.assert_called_once_with("qB 添加任务失败: 请求被拒绝 status=%s", 400)
        rendered = repr(warning.call_args)
        self.assertNotIn("PRIVATESECRET", rendered)
        self.assertNotIn("passkey", rendered)

    def test_qb_rejected_and_mixed_acks_are_not_recorded_as_downloaded(self):
        from tests.test_qbittorrent_523_compat import _Response

        for index, payload in enumerate(("Fails.", {"success_count": 1, "failure_count": 1},
                                         {"pending_count": 1, "failure_count": 1},
                                         {"added_torrent_ids": ["a" * 40], "failure_count": 1}), 1):
            with self.subTest(payload=payload):
                unknown = isinstance(payload, dict)
                client = QBittorrentClient(self.runtime["url"], api_key=self.runtime["api_key"])
                self.addCleanup(client.close)
                client._session.post = MagicMock(return_value=_Response(200, payload))
                entry_id = self._entry(self._subscription(), index)
                with (
                    patch("app.modules.download_dispatcher.QBittorrentClient", return_value=client),
                    patch("app.modules.download_dispatcher.get", side_effect=lambda key, default="": {
                        "QB_URL": self.runtime["url"], "QB_API_KEY": self.runtime["api_key"],
                    }.get(key, default)),
                ):
                    engine = RSSEngine()
                    self.addCleanup(engine.close)
                    result = engine.download(entry_id)
                    self.assertFalse(result["ok"], result)
                    entry = rss_repo.get_rss_entry(entry_id)
                    assert entry is not None
                    self.assertEqual(entry["status"], "failed")
                    self.assertEqual(entry["processed"], 0)
                    request = download_requests_repo.get_download_request(entry["download_request_id"])
                    assert request is not None
                    self.assertEqual(request["qb_status"], "outcome_unknown" if unknown else "failed")
                    self.assertEqual(bool(result.get("review_required")), unknown)
                    self.assertEqual(entry["failure_code"], "qb_outcome_unknown" if unknown else "qb_rejected")
                    self.assertFalse(engine.download(entry_id).get("already_processed"))
                self.assertEqual(client._session.post.call_count, 1)
