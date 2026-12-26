"""下载失败重投、后处理失败防重下载、RSS reset 与活跃任务防重回归。"""
from __future__ import annotations

from tests.support import assert_present

from typing import cast
from starlette.requests import Request

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from app import config, database as db
from app.clients.qbittorrent import TorrentAddResult
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.modules import download_dispatcher as dispatcher
from app.modules.rss import RSSEngine
from app.repositories.rss import bind_rss_entry_download
from app.routes import downloads_api, rss_api
from tests.support import (
    InitializedWebTestCase,
    isolated_test_database,
    seed_rss_entry_state,
)

_SETTLE_ERROR = "云端文件长时间未落稳；读取隔离目录失败: GuangYaReadRejected"
_ACTIVE = ("submitting", "submitted", "downloading", "outcome_unknown")


class FailedDownloadResubmitTests(InitializedWebTestCase):
    def setUp(self) -> None:
        self.enterContext(isolated_test_database())
        self.enterContext(patch.object(dispatcher, "get", return_value="http://qb.invalid"))
        self.enterContext(patch.object(
            dispatcher, "analyze_offline_url", return_value=SimpleNamespace(allowed=True, reason="")
        ))
        self.enterContext(patch.object(rss_api, "require_api_login"))
        self.enterContext(patch.object(downloads_api, "require_api_login"))
        self.sequence = 0

    def resource(self, **updates) -> tuple[int, int]:
        self.sequence += 1
        source = f"magnet:?xt=urn:btih:{self.sequence:040x}"
        item = dispatcher.DownloadInput("magnet", "Episode", source)
        request_id = int(dispatcher.create_request(item, "", "", origin="rss:test")["id"])
        fields = {
            "status": "failed", "targets": "guangya", "gy_status": "failed",
            "organize_started": -1, "organize_status": "failed",
            "organize_error": _SETTLE_ERROR, "organize_task_id": "",
            "strm_status": "skipped", "gy_target_dir": "old-isolated-stage",
            "gy_requested_target_dir": "target-parent", "gy_staging_parent_dir": "target-parent",
        }
        fields.update(updates)
        download_requests_repo.update_download_request(request_id, **fields)
        sub_id = rss_repo.add_rss_subscription(
            f"failed-{self.sequence}", f"https://example.invalid/{self.sequence}.xml",
            download_method="guangya", gy_target_dir="target-parent",
        )
        entry_id = int(rss_repo.add_rss_entry_with_media(
            sub_id, "Episode", f"entry-{self.sequence}",
            payload=json.dumps({"torrent_url": source}),
        )["id"])
        seed_rss_entry_state(entry_id, "submitting")
        bind_rss_entry_download(entry_id, dispatcher.request_key(item), "guangya")
        seed_rss_entry_state(entry_id, "downloaded")
        return request_id, entry_id

    @staticmethod
    def snapshot(entry_id: int) -> dict:
        row = rss_repo.get_rss_entry(entry_id)
        return {field: assert_present(row)[field] for field in (
            "id", "status", "processed", "created_at", "failure_code", "failure_retryable"
        )}

    @staticmethod
    def submitted(_row, **_kwargs) -> dict:
        return {"ok": True, "task_ids": ["gy-new-task"], "task_id": "gy-new-task"}

    def test_completed_download_with_failed_settle_is_not_retryable(self):
        request_id, entry_id = self.resource(status="completed", gy_status="completed")
        capabilities = dispatcher.download_resubmit_capabilities(download_requests_repo.get_download_request(request_id))
        self.assertFalse(capabilities["guangya"]["enabled"], capabilities)
        before = dict(assert_present(download_requests_repo.get_download_request(request_id)))
        with patch.object(dispatcher, "_submit_guangya") as backend:
            result = dispatcher.resubmit_download_request(request_id, "guangya")
            engine = RSSEngine()
            self.addCleanup(engine.close)
            rss_result = engine.download(entry_id)
        self.assertFalse(result["ok"], result)
        self.assertFalse(rss_result["ok"], rss_result)
        self.assertTrue(rss_result["existing"], rss_result)
        backend.assert_not_called()
        self.assertEqual(dict(assert_present(download_requests_repo.get_download_request(request_id))), before)
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 0)

    def test_resubmit_creates_successor_and_releases_old_attention(self):
        request_id, _entry_id = self.resource()
        with (
            patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as gy,
            patch.object(dispatcher, "_submit_qb") as qb,
        ):
            result = dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["created"])
        self.assertNotEqual(result["request_id"], request_id)
        gy.assert_called_once()
        qb.assert_not_called()
        successor = download_requests_repo.get_download_request(result["request_id"])
        assert successor is not None
        self.assertEqual(successor["gy_status"], "submitted")
        self.assertEqual(successor["gy_requested_target_dir"], "target-parent")
        self.assertNotEqual(successor["gy_target_dir"], "old-isolated-stage")
        old = download_requests_repo.get_download_request(request_id)
        assert old is not None
        self.assertEqual(old["organize_status"], "resubmitted")
        self.assertEqual(old["organize_error"], _SETTLE_ERROR)
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 0)

    def test_mixed_retry_only_retires_the_accepted_backend(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                request_id = self.both_failed_resource()
                receipt = (
                    {"ok": False, "error": "回执不完整", "outcome_unknown": True,
                     "partial_success": True, "task_ids": ["one-batch"]}
                    if uncertain else {"ok": False, "error": "光鸭未受理"}
                )
                with (
                    patch.object(dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "qB-ok"}) as qb,
                    patch.object(dispatcher, "_submit_guangya", return_value=receipt) as gy,
                ):
                    result = dispatcher.resubmit_download_request(request_id, "both")
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["succeeded"], ["qb"])
                self.assertTrue(result["source_attention_preserved"], result)
                qb.assert_called_once()
                gy.assert_called_once()
                old = assert_present(download_requests_repo.get_download_request(request_id))
                child = assert_present(download_requests_repo.get_download_request(result["request_id"]))
                self.assertEqual((old["qb_status"], old["gy_status"], old["organize_status"]),
                                 ("resubmitted", "failed", "failed"))
                self.assertEqual(child["gy_status"], "outcome_unknown" if uncertain else "failed")

    def test_retry_in_flight_reports_same_successor_without_repeating_dispatch(self):
        for target in ("guangya", "both"):
            with self.subTest(target=target):
                source_id = self.both_failed_resource()
                repeated = []

                def submit(row, **options):
                    repeated.append(dispatcher.resubmit_download_request(source_id, target))
                    return self.submitted(row, **options)

                with (
                    patch.object(dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "qb-ok"}) as qb,
                    patch.object(dispatcher, "_submit_guangya", side_effect=submit) as gy,
                ):
                    first = dispatcher.resubmit_download_request(source_id, target)
                self.assertTrue(first["ok"], first)
                gy.assert_called_once()
                self.assertEqual(qb.call_count, int(target == "both"))
                self.assertEqual(len(repeated), 1)
                self.assertFalse(repeated[0]["ok"])
                self.assertTrue(repeated[0]["duplicate"])
                self.assertEqual(repeated[0]["request_id"], first["request_id"])

    def test_unknown_descendant_blocks_stale_ancestor_after_other_target_completes(self):
        request_id = self.both_failed_resource()
        with (
            patch.object(dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "qB-ok"}),
            patch.object(dispatcher, "_submit_guangya", return_value={
                "ok": False, "outcome_unknown": True, "error": "回执丢失",
            }),
        ):
            result = dispatcher.resubmit_download_request(request_id, "both")
        successor_id = result["request_id"]
        download_requests_repo.update_download_request(
            successor_id, status="completed", qb_status="completed",
        )
        db.init_db()
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            stale = dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertFalse(stale["ok"], stale)
        self.assertFalse(stale.get("duplicate"), stale)
        backend.assert_not_called()
        source = assert_present(download_requests_repo.get_download_request(request_id))
        child = assert_present(download_requests_repo.get_download_request(successor_id))
        self.assertEqual((source["gy_status"], child["gy_status"]), ("failed", "outcome_unknown"))
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 1)

    def test_retry_admission_rechecks_the_chain_after_preflight(self):
        request_id, _entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", return_value={"ok": False, "error": "明确拒绝"}):
            successor_id = dispatcher.resubmit_download_request(request_id, "guangya")["request_id"]
        original = dispatcher.download_resubmit_capabilities

        def check_then_change(row, **options):
            enabled = original(row, **options)
            self.assertTrue(enabled["guangya"]["enabled"])
            download_requests_repo.update_download_request(successor_id, status="manual_review", gy_status="manual_review")
            return enabled

        with (
            patch.object(dispatcher, "download_resubmit_capabilities", side_effect=check_then_change),
            patch.object(dispatcher, "_submit_guangya") as submit,
        ):
            stale = dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertTrue(stale["retry_blocked"], stale)
        self.assertFalse(stale.get("duplicate"), stale)
        self.assertIn("同一重试链", stale["error"])
        submit.assert_not_called()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0], 2)

    def test_tracker_reconciles_failed_ancestor_after_verifying_lost_receipt(self):
        request_id, _entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", return_value={
            "ok": False, "outcome_unknown": True, "error": "回执丢失",
        }):
            result = dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertTrue(result["source_attention_preserved"], result)
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 1)
        unknown = assert_present(download_requests_repo.get_download_request(result["request_id"]))
        self.assertEqual(unknown["gy_status"], "outcome_unknown")

        tracked = assert_present(download_requests_repo.apply_download_tracker_update(
            unknown, status="downloading", gy_status="downloading", gy_task_id="verified-gy",
        ))
        self.assertEqual(tracked["gy_task_id"], "verified-gy")
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 0)
        old = assert_present(download_requests_repo.get_download_request(request_id))
        self.assertEqual((old["status"], old["gy_status"]), ("resubmitted", "resubmitted"))

    def both_failed_resource(self) -> int:
        request_id, _entry_id = self.resource(targets="both", qb_status="failed")
        with db.get_conn() as conn:
            conn.execute("UPDATE download_requests SET qb_save_path='' WHERE id=?", (request_id,))
        return request_id

    def test_download_page_batch_retries_failed_download(self):
        request_id, _entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            response = downloads_api.resubmit_issues_batch(
                cast(Request, None), {"request_ids": [request_id], "target": "guangya"}
            )
        body = json.loads(bytes(response.body))
        self.assertEqual(response.status_code, 200, body)
        self.assertEqual(body["succeeded"], 1, body)
        self.assertEqual(body["skipped"], 0, body)
        backend.assert_called_once()

    def test_download_center_qb_retry_keeps_rss_save_path_across_successors(self):
        source = "magnet:?xt=urn:btih:" + "c" * 40
        sub_id = rss_repo.add_rss_subscription(
            "qB explicit path", "https://example.invalid/qb.xml",
            download_method="qb", qb_save_path="/downloads/rss-specific",
        )
        entry_id = int(rss_repo.add_rss_entry_with_media(
            sub_id, "Episode", "qb-path", payload=json.dumps({"torrent_url": source}),
        )["id"])
        client = SimpleNamespace(
            add_torrent_detailed=lambda **_kwargs: None, close=lambda: None,
        )
        receipts = iter((
            TorrentAddResult(False, "qb_auth_failed", False),
            TorrentAddResult(False, "qb_rejected", False),
            TorrentAddResult(True),
        ))

        def add_torrent(**options):
            entry = assert_present(rss_repo.get_rss_entry(entry_id))
            request = assert_present(download_requests_repo.get_download_request(entry["download_request_id"]))
            self.assertEqual((request["qb_status"], request["qb_save_path"]), ("submitting", options["save_path"]))
            return next(receipts)

        with (
            patch.object(dispatcher, "QBittorrentClient", return_value=client),
            patch.object(client, "add_torrent_detailed", side_effect=add_torrent) as backend,
            # RSS 首投、待处理列表及重试派发各自从同一组配置取值。
            patch.dict(os.environ, QB_URL="http://qb.invalid", QB_CATEGORY="unified-category"),
            patch.object(dispatcher, "get", config.get),
        ):
            engine = RSSEngine()
            self.addCleanup(engine.close)
            first = engine.download(entry_id)
            self.assertFalse(first["ok"], first)
            original_id = first["request_id"]
            self.assertGreater(original_id, 0, first)
            for accepted in (False, True):
                rss_repo.update_rss_subscription(sub_id, {"qb_save_path": f"/downloads/changed-{accepted}"})
                listing = downloads_api.issues(cast(Request, None), page=1, page_size=20)
                page = json.loads(bytes(listing.body))
                retryable = [item["id"] for item in page["items"] if item["retry_targets"]["qb"]["enabled"]]
                self.assertIn(original_id, retryable)
                revision = page["target_revisions"]["qb"]
                self.assertTrue(revision)
                response = downloads_api.resubmit_issue(
                    original_id, cast(Request, None), {"target": "qb", "expected_target_revision": revision},
                )
                result = json.loads(bytes(response.body))
                self.assertEqual(response.status_code, 200 if accepted else 502, result)
                self.assertEqual(result["ok"], accepted, result)
                self.assertEqual(result["source_request_id"], original_id)
                self.assertGreater(result["request_id"], 0, result)
                self.assertNotEqual(result["request_id"], original_id)
                original_id = result["request_id"]
                entry = assert_present(rss_repo.get_rss_entry(entry_id))
                self.assertEqual(entry["download_request_id"], original_id)
                successor = assert_present(download_requests_repo.get_download_request(original_id))
                self.assertEqual(successor["qb_status"], "submitted" if accepted else "failed")
                self.assertEqual(successor["qb_save_path"], "/downloads/rss-specific")
        self.assertEqual(backend.call_count, 3)
        for call in backend.call_args_list:
            self.assertEqual(call.kwargs["save_path"], "/downloads/rss-specific")
            self.assertEqual(call.kwargs["category"], "unified-category")

    def test_normal_completed_backend_stays_nonretryable(self):
        request_id, _entry_id = self.resource(status="completed", gy_status="completed", organize_status="completed", organize_started=1)
        capabilities = dispatcher.download_resubmit_capabilities(download_requests_repo.get_download_request(request_id))
        self.assertFalse(capabilities["guangya"]["enabled"])
        with patch.object(dispatcher, "_submit_guangya") as backend:
            result = dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertFalse(result["ok"])
        backend.assert_not_called()

    def test_active_selected_backend_cannot_bypass_dedupe(self):
        for status in (*_ACTIVE, "resubmitted"):
            with self.subTest(status=status):
                request_id, _entry_id = self.resource(gy_status=status)
                with patch.object(dispatcher, "_submit_guangya") as backend:
                    result = dispatcher.resubmit_download_request(
                        request_id, "guangya", allow_completed=True
                    )
                self.assertFalse(result["ok"], result)
                backend.assert_not_called()

    def test_terminal_root_with_active_peer_is_not_archived(self):
        for status in _ACTIVE:
            with self.subTest(status=status):
                request_id, entry_id = self.resource(qb_status=status, targets="both")
                get_download_request_result = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result is not None
                key = get_download_request_result["request_key"]
                capabilities = dispatcher.download_resubmit_capabilities(
                    download_requests_repo.get_download_request(request_id), allow_completed=True
                )
                self.assertFalse(capabilities["guangya"]["enabled"], capabilities)
                with patch.object(dispatcher, "_submit_guangya") as backend:
                    result = dispatcher.resubmit_download_request(request_id, "guangya")
                    rss_result = RSSEngine().download(entry_id)
                self.assertFalse(result["ok"], result)
                self.assertTrue(rss_result["existing"], rss_result)
                backend.assert_not_called()
                get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result_2 is not None
                self.assertEqual(get_download_request_result_2["request_key"], key)
                self.assertEqual(rss_repo.update_rss_entries_processed([entry_id], False), 0)

    def test_rss_reset_api_reopens_only_linked_failed_download(self):
        request_id, entry_id = self.resource()
        healthy_id, healthy_entry = self.resource(status="completed", gy_status="completed", organize_status="completed", organize_started=1)
        before = rss_repo.get_rss_entry(entry_id)
        response = rss_api.mark_entries(cast(Request, None), {
            "entry_ids": [entry_id, healthy_entry], "processed": False,
        })
        body = json.loads(bytes(response.body))
        self.assertEqual(body["updated"], 1, body)
        reset = rss_repo.get_rss_entry(entry_id)
        assert reset is not None
        self.assertEqual((reset["status"], reset["processed"], reset["processed_at"]), ("pending", 0, None))
        assert before is not None
        self.assertEqual(reset["download_request_key"], before["download_request_key"])
        self.assertEqual(reset["download_backend"], "guangya")
        get_rss_entry_result = rss_repo.get_rss_entry(healthy_entry)
        assert get_rss_entry_result is not None
        self.assertEqual(get_rss_entry_result["status"], "downloaded")
        get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_3 is not None
        self.assertEqual(get_download_request_result_3["organize_status"], "failed")
        get_download_request_result_4 = download_requests_repo.get_download_request(healthy_id)
        assert get_download_request_result_4 is not None
        self.assertEqual(get_download_request_result_4["organize_status"], "completed")

    def test_legacy_failed_settle_receipt_is_retryable_after_schema_upgrade(self):
        request_id, entry_id = self.resource()
        # 旧库只有内容 key：必须经一次 schema 迁移建立归属，不能在查询时猜当前 owner。
        with db.get_conn() as conn:
            conn.execute("UPDATE rss_entries SET download_request_id=NULL WHERE id=?", (entry_id,))
            conn.execute("PRAGMA user_version=35")
        db.init_db()
        entry = assert_present(rss_repo.get_rss_entry(entry_id))
        self.assertEqual(entry["delivery_request_id"], request_id)
        engine = RSSEngine()
        self.addCleanup(engine.close)
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            result = engine.download(entry_id)
        self.assertTrue(result["ok"], result)
        self.assertNotEqual(result["request_id"], request_id)
        backend.assert_called_once()

    def test_rss_direct_download_retries_failed_download_without_manual_reset(self):
        request_id, entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            result = RSSEngine().download(entry_id)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["existing"], result)
        self.assertNotEqual(result["request_id"], request_id)
        backend.assert_called_once()
        get_rss_entry_result_2 = rss_repo.get_rss_entry(entry_id)
        assert get_rss_entry_result_2 is not None
        self.assertEqual(get_rss_entry_result_2["status"], "downloaded")
        get_download_request_result_5 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5["organize_status"], "resubmitted")
        with db.get_conn() as conn:
            log = conn.execute(
                "SELECT rss_item_id,path FROM download_log WHERE request_id=? AND source='guangya'",
                (result["request_id"],),
            ).fetchone()
        get_rss_entry_result_3 = rss_repo.get_rss_entry(entry_id)
        assert get_rss_entry_result_3 is not None
        self.assertEqual(log["rss_item_id"], get_rss_entry_result_3["rss_item_id"])
        self.assertEqual(log["path"], "[magnet]")

    def test_rss_download_after_reset_uses_the_same_successor_retry(self):
        request_id, entry_id = self.resource()
        self.assertEqual(rss_repo.update_rss_entries_processed([entry_id], False), 1)
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            result = RSSEngine().download(entry_id)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["existing"], result)
        self.assertNotEqual(result["request_id"], request_id)
        backend.assert_called_once()

    def test_binding_failed_download_does_not_reproject_it_as_downloaded(self):
        request_id, entry_id = self.resource()
        seed_rss_entry_state(entry_id, "pending")
        self.assertTrue(rss_repo.claim_rss_entry(entry_id))
        get_download_request_result_6 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_6 is not None
        bind_rss_entry_download(entry_id, get_download_request_result_6["request_key"], "guangya")
        row = rss_repo.get_rss_entry(entry_id)
        assert row is not None
        self.assertEqual((row["status"], row["processed"]), ("submitting", 0))

    def test_binding_active_download_still_projects_backend_acceptance(self):
        request_id, entry_id = self.resource(status="submitted", gy_status="submitted")
        seed_rss_entry_state(entry_id, "pending")
        self.assertTrue(rss_repo.claim_rss_entry(entry_id))
        get_download_request_result_7 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_7 is not None
        bind_rss_entry_download(entry_id, get_download_request_result_7["request_key"], "guangya")
        row = rss_repo.get_rss_entry(entry_id)
        assert row is not None
        self.assertEqual((row["status"], row["processed"]), ("downloaded", 1))

    def test_rss_healthy_active_and_unknown_downloads_keep_dedupe(self):
        for status in ("completed", *_ACTIVE):
            with self.subTest(status=status):
                _request_id, entry_id = self.resource(
                    status="completed" if status == "completed" else "submitted",
                    gy_status=status, organize_status="completed" if status == "completed" else "failed"
                )
                self.assertEqual(rss_repo.update_rss_entries_processed([entry_id], False), 0)
                with patch.object(dispatcher, "_submit_guangya") as backend:
                    result = RSSEngine().download(entry_id)
                self.assertTrue(result["existing"], result)
                backend.assert_not_called()

    def test_duplicate_rss_entries_submit_failed_source_only_once(self):
        request_id, entry_id = self.resource()
        entry = rss_repo.get_rss_entry(entry_id)
        assert entry is not None
        second_id = int(rss_repo.add_rss_entry_with_media(
            entry["rss_item_id"], "Duplicate", "duplicate-guid", payload=entry["payload"]
        )["id"])
        seed_rss_entry_state(second_id, "submitting")
        bind_rss_entry_download(second_id, entry["download_request_key"], "guangya")
        seed_rss_entry_state(second_id, "downloaded")
        with patch.object(dispatcher, "_submit_guangya", side_effect=self.submitted) as backend:
            result = RSSEngine().download_many([entry_id, second_id])
        self.assertEqual(result["success_count"], 1, result)
        self.assertEqual(result["existing_count"], 1, result)
        self.assertEqual(result["failure_count"], 0, result)
        backend.assert_called_once()
        get_download_request_result_8 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_8 is not None
        self.assertEqual(get_download_request_result_8["organize_status"], "resubmitted")

    def test_failed_rss_resubmit_does_not_clear_original_attention(self):
        request_id, entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", return_value={"ok": False, "error": "Rejected"}):
            result = RSSEngine().download(entry_id)
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["existing"], result)
        row = rss_repo.get_rss_entry(entry_id)
        assert row is not None
        self.assertEqual((row["status"], row["processed"]), ("failed", 0))
        get_download_request_result_9 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_9 is not None
        self.assertEqual(get_download_request_result_9["organize_status"], "failed")
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 1)

    def test_unknown_rss_resubmit_keeps_manual_review_and_dedupe(self):
        request_id, entry_id = self.resource()
        with patch.object(dispatcher, "_submit_guangya", return_value={
            "ok": False, "outcome_unknown": True, "error": "Receipt unavailable",
        }) as backend:
            result = RSSEngine().download(entry_id)
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["review_required"], result)
        get_rss_entry_result_4 = rss_repo.get_rss_entry(entry_id)
        assert get_rss_entry_result_4 is not None
        self.assertEqual(get_rss_entry_result_4["processed"], 0)
        get_download_request_result_10 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_10 is not None
        self.assertEqual(get_download_request_result_10["organize_status"], "failed")
        backend.assert_called_once()
        with patch.object(dispatcher, "_submit_guangya") as backend:
            repeated = RSSEngine().download(entry_id)
        self.assertFalse(repeated["ok"], repeated)
        backend.assert_not_called()

    def test_snapshot_reset_can_reopen_linked_downloaded_failure(self):
        _request_id, entry_id = self.resource()
        self.assertEqual(rss_repo.update_rss_entries_processed_snapshot([self.snapshot(entry_id)], False), 1)
        row = rss_repo.get_rss_entry(entry_id)
        assert row is not None
        self.assertEqual((row["status"], row["processed"]), ("pending", 0))

    def test_snapshot_reset_is_atomic_when_another_download_is_healthy(self):
        _request_id, entry_id = self.resource()
        _healthy_request, healthy_entry = self.resource(status="completed", gy_status="completed", organize_status="completed", organize_started=1)
        rows = [self.snapshot(entry_id), self.snapshot(healthy_entry)]
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO rss_entry_media(rss_entry_id,skip_reason,created_at,updated_at) "
                "VALUES(?,'keep','old','old')",
                [(entry_id,), (healthy_entry,)],
            )
        self.assertEqual(rss_repo.update_rss_entries_processed_snapshot(rows, False), 0)
        get_rss_entry_result_5 = rss_repo.get_rss_entry(entry_id)
        assert get_rss_entry_result_5 is not None
        self.assertEqual(get_rss_entry_result_5["status"], "downloaded")
        get_rss_entry_result_6 = rss_repo.get_rss_entry(healthy_entry)
        assert get_rss_entry_result_6 is not None
        self.assertEqual(get_rss_entry_result_6["status"], "downloaded")
        with db.get_conn() as conn:
            media = conn.execute("SELECT skip_reason,updated_at FROM rss_entry_media WHERE rss_entry_id IN (?,?)",
                                 (entry_id, healthy_entry)).fetchall()
        self.assertEqual([tuple(row) for row in media], [("keep", "old"), ("keep", "old")])
        # 普通显式入口只更新合格条目；Agent 快照入口则必须全批次原子拒绝。
        self.assertEqual(rss_repo.update_rss_entries_processed([entry_id, healthy_entry], False), 1)
        with db.get_conn() as conn:
            media = {row["rss_entry_id"]: row["skip_reason"] for row in conn.execute(
                "SELECT rss_entry_id,skip_reason FROM rss_entry_media WHERE rss_entry_id IN (?,?)",
                (entry_id, healthy_entry),
            )}
        self.assertEqual(media, {entry_id: "", healthy_entry: "keep"})

    def test_retry_fence_blocks_backend_or_peer_becoming_active_after_capability_check(self):
        for field in ("gy_status", "qb_status"):
            for status in _ACTIVE:
                with self.subTest(field=field, status=status):
                    request_id, _entry_id = self.resource()
                    get_download_request_result_11 = download_requests_repo.get_download_request(request_id)
                    assert get_download_request_result_11 is not None
                    original_key = get_download_request_result_11["request_key"]
                    original = dispatcher.download_resubmit_capabilities

                    def checked_then_changed(
                        row, *, source_id=request_id, changed_field=field,
                        changed_status=status, capability_fn=original, **kwargs,
                    ):
                        capability = capability_fn(row, **kwargs)
                        download_requests_repo.update_download_request(source_id, **{changed_field: changed_status})
                        return capability

                    with (
                        patch.object(dispatcher, "download_resubmit_capabilities", side_effect=checked_then_changed),
                        patch.object(dispatcher, "_submit_guangya") as backend,
                    ):
                        result = dispatcher.resubmit_download_request(request_id, "guangya")
                    self.assertFalse(result["ok"], result)
                    self.assertTrue(result.get("retry_blocked"), result)
                    get_download_request_result_12 = download_requests_repo.get_download_request(request_id)
                    assert get_download_request_result_12 is not None
                    self.assertEqual(get_download_request_result_12["request_key"], original_key)
                    backend.assert_not_called()
