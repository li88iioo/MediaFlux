"""下载管理待处理与日志批量操作契约。"""
from __future__ import annotations

from tests.support import assert_present

import os
import re
import sqlite3
import threading
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.config import web_credentials
from app.main import create_app
from tests.support import IsolatedDatabaseTestCase


class DownloadManagementBatchApiTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        from tests.support import initialized_web_runtime
        self.enterContext(initialized_web_runtime())
        with db.get_conn() as conn:
            conn.execute("DELETE FROM download_log")
            conn.execute("DELETE FROM download_requests")
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.client.close()

    @staticmethod
    def _csrf_token(response) -> str:
        match = re.search(r'name="csrf_token" (?:content|value)="([^"]+)"', response.text)
        if not match:
            raise AssertionError("页面未输出 CSRF Token")
        return match.group(1)

    def _headers(self) -> dict[str, str]:
        login = self.client.get("/login")
        username, password = web_credentials()
        response = self.client.post(
            "/login",
            data={
                "csrf_token": self._csrf_token(login),
                "username": username,
                "password": password,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        return {"X-CSRF-Token": self._csrf_token(self.client.get("/downloads"))}

    @staticmethod
    def _attention(key: str) -> int:
        request_id, created = download_requests_repo.create_download_request(
            key,
            "magnet",
            title=key,
            source_value=f"magnet:?xt=urn:btih:{'a' * 40}",
            origin="web",
        )
        if not created:
            raise AssertionError("测试下载请求未创建")
        download_requests_repo.update_download_request(
            request_id,
            status="failed",
            qb_status="failed",
            error="qB: test failure",
        )
        return request_id

    def test_batch_clear_issues_preserves_requests_logs_tasks_and_files_boundary(self):
        first = self._attention("batch-clear:first")
        second = self._attention("batch-clear:second")
        normal, created = download_requests_repo.create_download_request(
            "batch-clear:normal",
            "magnet",
            title="normal",
            source_value=f"magnet:?xt=urn:btih:{'b' * 40}",
        )
        self.assertTrue(created)
        log_id = download_requests_repo.add_download_log("qb", title="audit", request_id=first)

        response = self.client.post(
            "/api/downloads/issues/batch/clear",
            headers=self._headers(),
            json={"request_ids": [first, second, first, normal, 999999]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "ok": True,
            "requested": 4,
            "cleared": 2,
            "already_cleared": 0,
            "skipped": 2,
        })
        assert (download_requests_repo.get_download_request(first)) is not None
        assert (download_requests_repo.get_download_request(second)) is not None
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(), 0)
        self.assertEqual(download_requests_repo.count_download_logs(), 1)
        self.assertEqual(download_requests_repo.list_download_logs()[0]["id"], log_id)
        self.assertIn("批量", assert_present(download_requests_repo.get_download_request(first))["attention_clear_note"])

    def test_batch_clear_uses_bounded_sql_and_preserves_all_other_fields(self):
        request_ids = [self._attention(f"query-budget:{index}") for index in range(80)]
        self.assertEqual(
            download_requests_repo.clear_download_request_attentions(request_ids[30:50])["cleared"],
            request_ids[30:50],
        )
        for request_id in request_ids[50:]:
            download_requests_repo.update_download_request(request_id, status="pending", qb_status="")
        before = {request_id: dict(assert_present(download_requests_repo.get_download_request(request_id))) for request_id in request_ids}
        log_id = download_requests_repo.add_download_log("qb", title="审计记录", request_id=request_ids[0])
        headers = self._headers()
        statements = []
        original_connect = db._connect

        def connect():
            conn = original_connect()
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(db, "_connect", side_effect=connect):
            response = self.client.post(
                "/api/downloads/issues/batch/clear", headers=headers,
                json={"request_ids": request_ids + list(range(999900, 999920))},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "ok": True, "requested": 100, "cleared": 30,
            "already_cleared": 20, "skipped": 50,
        })
        for request_id, original in before.items():
            get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
            assert get_download_request_result_3 is not None
            current = dict(get_download_request_result_3)
            if request_id in request_ids[:30]:
                self.assertTrue(current["attention_cleared_at"])
                self.assertEqual(current["attention_clear_note"], "用户已批量将本记录移出待处理；原状态、错误与下载日志均保留")
                for field in ("attention_cleared_at", "attention_clear_note", "updated_at"):
                    current[field] = original[field]
            self.assertEqual(current, original)
        self.assertEqual([row["id"] for row in download_requests_repo.list_download_logs()], [log_id])
        queries = [sql for sql in statements if "download_requests" in sql.lower()
                   and sql.lstrip().upper().startswith(("SELECT", "UPDATE"))]
        self.assertLessEqual(len(queries), 2, f"100条记录执行了{len(queries)}条下载请求SQL")

    def test_single_clear_preserves_response_note_and_missing_status(self):
        request_id = self._attention("single-clear:contract")
        headers = self._headers()
        path = f"/api/downloads/issues/{request_id}/clear"
        first = self.client.post(path, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {
            "ok": True, "request_id": request_id,
            "already_cleared": False, "message": "已移出待处理",
        })
        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(
            get_download_request_result["attention_clear_note"],
            "用户已将本记录移出待处理；原状态、错误与下载日志均保留",
        )
        get_download_request_result_4 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_4 is not None
        snapshot = dict(get_download_request_result_4)
        repeated = self.client.post(path, headers=headers)
        self.assertEqual(repeated.json(), {**first.json(), "already_cleared": True})
        get_download_request_result_5 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_5 is not None
        self.assertEqual(dict(get_download_request_result_5), snapshot)
        for missing in (0, -1, 999999):
            with self.subTest(missing=missing):
                response = self.client.post(f"/api/downloads/issues/{missing}/clear", headers=headers)
                self.assertEqual(response.status_code, 404)

    def test_issue_confirmation_clears_only_seen_failures_on_a_dual_download(self):
        headers = self._headers()
        for first, later, batch in (("qb", "guangya", True), ("guangya", "qb", False)):
            with self.subTest(first=first, batch=batch):
                request_id = self._attention(f"dual-clear:{first}")
                fields = {"qb": "qb_status", "guangya": "gy_status"}
                download_requests_repo.update_download_request(
                    request_id, targets="both", status="downloading",
                    **{fields[first]: "failed", fields[later]: "downloading"},
                )
                first_log = download_requests_repo.add_download_log(first, title="先失败", request_id=request_id, status="failed")
                card = self.client.get("/api/downloads/issues").json()["items"][0]
                self.assertEqual([stage["key"] for stage in card["stages"]], [first])
                expected = card["attention_revisions"]

                download_requests_repo.update_download_request(request_id, status="failed", **{fields[later]: "failed"})
                later_log = download_requests_repo.add_download_log(later, title="后失败", request_id=request_id, status="failed")
                if batch:
                    response = self.client.post("/api/downloads/issues/batch/clear", headers=headers, json={
                        "request_ids": [request_id], "expected_revisions": {str(request_id): expected},
                    })
                    self.assertEqual(response.json()["cleared"], 1)
                else:
                    response = self.client.post(f"/api/downloads/issues/{request_id}/clear", headers=headers,
                                                json={"expected_revisions": expected})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 1)
                refreshed = self.client.get("/api/downloads/issues").json()["items"][0]
                self.assertEqual([stage["key"] for stage in refreshed["stages"]], [later])
                self.assertNotEqual(expected, refreshed["attention_revisions"])
                row = assert_present(download_requests_repo.get_download_request(request_id))
                self.assertFalse(row["attention_cleared_at"])
                self.assertEqual((row["qb_status"], row["gy_status"]), ("failed", "failed"))
                self.assertEqual(download_requests_repo.download_acknowledged_targets(row), {first})
                with self.assertRaises(download_requests_repo.DownloadRequestRetryFenceError):
                    download_requests_repo.create_download_request(
                        f"repeat-acknowledged:{first}", "magnet", initial_targets=first,
                        retry_source_request_id=request_id, retry_source_status="failed",
                    )
                self.assertIn(first_log, [row["id"] for row in download_requests_repo.list_download_logs()])
                self.assertIn(later_log, [row["id"] for row in download_requests_repo.list_download_logs()])
                self.assertEqual(self.client.post(f"/api/downloads/issues/{request_id}/clear", headers=headers,
                    json={"expected_revisions": refreshed["attention_revisions"]}).status_code, 200)
                self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 0)

    def test_new_failure_after_unknown_outcome_cannot_be_cleared_by_old_snapshot(self):
        request_id = self._attention("unknown-outcome")
        headers = self._headers()
        path = f"/api/downloads/issues/{request_id}/clear"
        download_requests_repo.update_download_request(
            request_id, targets="both", status="manual_review", qb_status="outcome_unknown", gy_status="completed",
        )
        card = self.client.get("/api/downloads/issues").json()["items"][0]
        original = {"expected_revisions": card["attention_revisions"]}
        self.assertEqual(self.client.post(path, headers=headers, json=original).status_code, 200)
        row = assert_present(download_requests_repo.get_download_request(request_id))
        self.assertEqual([stage["status"] for stage in download_requests_repo.download_request_review_stages(row)],
                         ["outcome_unknown"])
        download_requests_repo.update_download_request(request_id, status="completed", qb_status="failed")
        self.assertEqual(self.client.post(path, headers=headers, json=original).status_code, 409)
        current = self.client.get("/api/downloads/issues").json()["items"][0]
        self.assertEqual([(stage["key"], stage["status"]) for stage in current["stages"]], [("qb", "failed")])

    def test_batch_clear_sql_failure_rolls_back_every_record(self):
        ids = [self._attention(f"clear-rollback:{index}") for index in range(3)]
        before = [dict(assert_present(download_requests_repo.get_download_request(request_id))) for request_id in ids]
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_attention_clear BEFORE UPDATE OF attention_cleared_at "
                f"ON download_requests WHEN NEW.id={ids[1]} "
                "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"
            )
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic write failure"):
                download_requests_repo.clear_download_request_attentions(ids)
            self.assertEqual([dict(assert_present(download_requests_repo.get_download_request(request_id))) for request_id in ids], before)
        finally:
            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER reject_attention_clear")

    def test_single_and_batch_clear_share_one_serialized_decision(self):
        ids = [self._attention(f"clear-race:{index}") for index in range(5)]
        gate = threading.Barrier(3)
        results, errors = [], []

        def clear(batch):
            try:
                gate.wait(timeout=5)
                results.append((batch, download_requests_repo.clear_download_request_attentions(
                    ids if batch else ids[:1], batch=batch,
                )))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=clear, args=(batch,)) for batch in (False, True)]
        for thread in threads:
            thread.start()
        gate.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sum(len(result["cleared"]) for _, result in results), 5)
        self.assertEqual(sum(len(result["already_cleared"]) for _, result in results), 1)
        for batch, result in results:
            for request_id in result["cleared"]:
                get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result_2 is not None
                self.assertEqual(
                    get_download_request_result_2["attention_clear_note"],
                    f"用户已{'批量' if batch else ''}将本记录移出待处理；原状态、错误与下载日志均保留",
                )

    def test_batch_clear_logs_deletes_only_selected_audit_rows(self):
        request_id = self._attention("batch-log:request")
        first = download_requests_repo.add_download_log("qb", title="first", request_id=request_id)
        second = download_requests_repo.add_download_log("guangya", title="second", request_id=request_id)
        third = download_requests_repo.add_download_log("qb", title="third", request_id=request_id)

        response = self.client.post(
            "/api/downloads/logs/batch/clear",
            headers=self._headers(),
            json={"log_ids": [first, second, first, 999999]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "ok": True,
            "requested": 3,
            "deleted": 2,
            "missing": 1,
        })
        self.assertEqual([int(row["id"]) for row in download_requests_repo.list_download_logs()], [third])
        assert (download_requests_repo.get_download_request(request_id)) is not None
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(), 1)

    def test_log_page_is_clamped_after_last_page_batch_cleanup(self):
        log_ids = [download_requests_repo.add_download_log("qb", title=f"log-{index}") for index in range(21)]
        headers = self._headers()
        before = self.client.get(
            "/api/downloads/logs?page=2&page_size=20",
            headers=headers,
        )
        self.assertEqual(before.status_code, 200)
        self.assertEqual(before.json()["page"], 2)
        self.assertEqual(len(before.json()["items"]), 1)
        last_page_id = int(before.json()["items"][0]["id"])
        self.assertEqual(last_page_id, log_ids[0])

        cleared = self.client.post(
            "/api/downloads/logs/batch/clear",
            headers=headers,
            json={"log_ids": [last_page_id]},
        )
        self.assertEqual(cleared.status_code, 200)

        after = self.client.get(
            "/api/downloads/logs?page=2&page_size=20",
            headers=headers,
        )
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.json()["page"], 1)
        self.assertEqual(after.json()["pages"], 1)
        self.assertEqual(len(after.json()["items"]), 20)

    def test_filtered_log_clear_spans_pages_and_preserves_new_logs_requests_and_files(self):
        request_id = self._attention("filtered-clear")
        original = dict(assert_present(download_requests_repo.get_download_request(request_id)))
        media = db.resolve_db_path().with_name("preserved.mkv")
        media.write_bytes(b"downloaded media")
        matching = [
            download_requests_repo.add_download_log("guangya_share", status="failed", request_id=request_id,
                                title=title, path=path, backend_task_id=backend, error=error)
            for title, path, backend, error in (
                ("needle", "", "", ""), ("", "needle", "", ""),
                ("", "", "needle", ""), ("", "", "", "needle"),
            )
        ]
        matching.extend(download_requests_repo.add_download_log("guangya_share", title="needle", status="failed",
                                            request_id=request_id) for _ in range(101))
        preserved = [
            download_requests_repo.add_download_log("qb", title="needle", status="failed"),
            download_requests_repo.add_download_log("guangya_share", title="needle", status="success"),
            download_requests_repo.add_download_log("guangya_share", title="other", status="failed"),
        ]
        filters = {"source": "guangya_share", "status": "failed", "keyword": " needle "}
        headers = self._headers()
        page = self.client.get("/api/downloads/logs", headers=headers,
                               params={**filters, "page": 3, "page_size": 20}).json()
        self.assertEqual((page["total"], page["pages"], page["page"]), (105, 6, 3))
        self.assertEqual(page["through_id"], matching[-1])
        self.assertGreater(page["through_id"], page["items"][0]["id"])
        newer = download_requests_repo.add_download_log("guangya_share", title="needle", status="failed")

        with patch("app.routes.downloads_api.remove_qb_tasks") as remove, patch(
            "app.routes.downloads_api._qb"
        ) as backend:
            response = self.client.post("/api/downloads/logs/batch/clear", headers=headers,
                                        json={"scope": "filtered", **filters,
                                              "through_id": page["through_id"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "requested": 105, "deleted": 105, "missing": 0})
        self.assertEqual({row["id"] for row in download_requests_repo.list_download_logs()}, {*preserved, newer})
        self.assertEqual(dict(assert_present(download_requests_repo.get_download_request(request_id))), original)
        self.assertEqual(media.read_bytes(), b"downloaded media")
        remove.assert_not_called()
        backend.assert_not_called()
        after = self.client.get("/api/downloads/logs", headers=headers,
                                params={**filters, "page": 3, "page_size": 20}).json()
        self.assertEqual((after["total"], after["pages"], after["page"]), (1, 1, 1))
        self.assertEqual(after["through_id"], newer)

    def test_filtered_log_clear_requires_explicit_filters_and_integer_snapshot(self):
        log_id = download_requests_repo.add_download_log("qb", title="keep")
        headers = self._headers()
        valid = {"scope": "filtered", "source": "", "status": "", "keyword": "", "through_id": log_id}
        invalid: list[dict[str, Any]] = [
            {key: value for key, value in valid.items() if key != missing}
            for missing in valid
        ]
        invalid.extend({**valid, key: value} for key, value in (
            ("source", None), ("status", False), ("keyword", []),
            ("through_id", True), ("through_id", "1"), ("through_id", 1.0),
            ("through_id", -1), ("through_id", 2**63), ("scope", "all"),
            ("log_ids", [log_id]), ("sources", "qb"),
        ))
        invalid.extend(({"log_ids": [log_id], "keyword": "keep"}, {"log_ids": [log_id], "scpoe": "filtered"}))
        for body in invalid:
            with self.subTest(body=body):
                response = self.client.post("/api/downloads/logs/batch/clear", headers=headers, json=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(download_requests_repo.count_download_logs(), 1)

    def test_empty_snapshot_and_explicit_unfiltered_clear_do_not_delete_newer_logs(self):
        headers = self._headers()
        filters = {"scope": "filtered", "source": "", "status": "", "keyword": ""}
        empty = self.client.get("/api/downloads/logs", headers=headers).json()
        self.assertEqual((empty["through_id"], empty["total"], empty["pages"], empty["page"]), (0, 0, 0, 1))
        first = download_requests_repo.add_download_log("qb", title="first")
        cleared = self.client.post("/api/downloads/logs/batch/clear", headers=headers,
                                   json={**filters, "through_id": 0})
        self.assertEqual(cleared.json(), {"ok": True, "requested": 0, "deleted": 0, "missing": 0})
        self.assertEqual(download_requests_repo.count_download_logs(), 1)
        snapshot = self.client.get("/api/downloads/logs", headers=headers).json()
        self.assertEqual(snapshot["through_id"], first)
        newer = download_requests_repo.add_download_log("guangya", title="newer", status="success")
        response = self.client.post("/api/downloads/logs/batch/clear", headers=headers,
                                    json={**filters, "through_id": snapshot["through_id"]})
        self.assertEqual(response.json()["deleted"], 1)
        self.assertEqual([row["id"] for row in download_requests_repo.list_download_logs()], [newer])

    def test_log_page_metadata_and_items_share_a_read_snapshot(self):
        first = download_requests_repo.add_download_log("qb", title="visible")
        headers = self._headers()
        original_connect = db._connect
        inserted = []

        def interleave(statement):
            if statement.startswith("SELECT * FROM download_log") and not inserted:
                with db.get_conn() as writer:
                    cursor = writer.execute(
                        "INSERT INTO download_log(source,title,created_at) VALUES('qb','newer',?)", (db.now(),),
                    )
                    inserted.append(cursor.lastrowid)

        def connect():
            conn = original_connect()
            conn.set_trace_callback(interleave)
            return conn

        with patch.object(db, "_connect", side_effect=connect):
            response = self.client.get("/api/downloads/logs", headers=headers)
        self.assertEqual(response.status_code, 200)
        page = response.json()
        self.assertEqual(len(inserted), 1)
        self.assertEqual((page["total"], page["through_id"]), (1, first))
        self.assertEqual([item["id"] for item in page["items"]], [first])
        self.assertEqual(download_requests_repo.count_download_logs(), 2)

    def test_resubmit_rechecks_displayed_target_before_first_and_each_later_request(self):
        ids = [self._attention(f"batch-switch:{index}") for index in range(3)]
        headers = self._headers()
        endpoint = "/api/downloads/issues/batch/resubmit"
        with patch.dict(os.environ, QB_URL="http://qb-a.invalid") as settings:
            revision = self.client.get("/api/downloads/issues").json()["target_revisions"]["qb"]
            choices = {"target": "qb", "expected_target_revision": revision}

            def switch(request_id, target, *, qb_runtime_config, **kwargs):
                self.assertEqual(qb_runtime_config["url"], "http://qb-a.invalid")
                settings["QB_URL"] = "http://qb-b.invalid"
                return {"ok": True, "request_id": 100, "status": "submitted", "succeeded": ["qb"]}

            with patch("app.routes.downloads_api.resubmit_download_request", side_effect=switch) as retry:
                response = self.client.post(endpoint, headers=headers, json={**choices, "request_ids": ids})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([row["outcome"] for row in response.json()["items"]],
                                 ["succeeded", "skipped", "skipped"])
                single = f"/api/downloads/issues/{ids[1]}/resubmit"
                self.assertEqual(self.client.post(single, headers=headers, json=choices).status_code, 409)
                stale = self.client.post(endpoint, headers=headers, json={**choices, "request_ids": ids[1:]})
                self.assertEqual(stale.status_code, 409)
                retry.assert_called_once()

    def test_batch_resubmit_contains_partial_failures_and_skips(self):
        succeeded_id = self._attention("batch-resubmit:succeeded")
        disabled_id = self._attention("batch-resubmit:disabled")
        partial_id = self._attention("batch-resubmit:partial")
        review_id = self._attention("batch-resubmit:review")
        failed_id = self._attention("batch-resubmit:failed")
        interrupted_id = self._attention("batch-resubmit:interrupted")

        def capabilities(row):
            enabled = int(row["id"]) != disabled_id
            reason = "原资源不支持此目标" if not enabled else ""
            return {
                "qb": {"enabled": enabled, "reason": reason},
                "guangya": {"enabled": enabled, "reason": reason},
                "both": {"enabled": enabled, "reason": reason},
            }

        def resubmit(request_id: int, target: str, *, qb_runtime_config, guangya_credential_generation, guangya_rules):
            self.assertIsInstance(qb_runtime_config, dict)
            self.assertIsNotNone(guangya_rules)
            self.assertEqual(guangya_credential_generation, 0)
            self.assertEqual(target, "both")
            if request_id == succeeded_id:
                return {
                    "ok": True,
                    "request_id": 101,
                    "status": "submitted",
                    "succeeded": ["qb", "guangya"],
                    "failed": [],
                    "error": "",
                }
            if request_id == partial_id:
                return {
                    "ok": True,
                    "request_id": 102,
                    "status": "submitted",
                    "succeeded": ["qb"],
                    "failed": ["guangya"],
                    "error": "guangya failed",
                }
            if request_id == review_id:
                return {
                    "ok": True,
                    "request_id": 103,
                    "status": "submitted",
                    "succeeded": ["qb"],
                    "failed": ["guangya"],
                    "review_required": True,
                    "unknown_targets": ["guangya"],
                    "error": "private backend failure",
                }
            if request_id == failed_id:
                return {"ok": False, "status": "failed", "error": "下载器明确拒绝"}
            raise RuntimeError("private backend failure")

        with (
            patch("app.routes.downloads_api.download_resubmit_capabilities", side_effect=capabilities),
            patch("app.routes.downloads_api.resubmit_download_request", side_effect=resubmit) as submit,
        ):
            response = self.client.post(
                "/api/downloads/issues/batch/resubmit",
                headers=self._headers(),
                json={
                    "request_ids": [
                        succeeded_id,
                        disabled_id,
                        partial_id,
                        review_id,
                        failed_id,
                        interrupted_id,
                        999999,
                    ],
                    "target": "both",
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["requested"], 7)
        self.assertEqual(payload["succeeded"], 1)
        self.assertEqual(payload["partial"], 1)
        self.assertEqual(payload["review_required"], 2)
        self.assertEqual(payload["failed"], 1)
        self.assertEqual(payload["skipped"], 2)
        self.assertEqual(
            [item["outcome"] for item in payload["items"]],
            ["succeeded", "skipped", "partial", "manual_review", "failed", "manual_review", "skipped"],
        )
        review = payload["items"][3]
        self.assertEqual(review["succeeded"], ["qb"])
        self.assertEqual(review["unknown_targets"], ["guangya"])
        self.assertEqual(
            [call.args for call in submit.call_args_list],
            [(request_id, "both") for request_id in (succeeded_id, partial_id, review_id, failed_id, interrupted_id)],
        )
        self.assertNotIn("private backend failure", str(payload))

    def test_browser_batch_resubmit_reports_unknown_backend_receipt(self):
        from urllib.parse import urlsplit

        from app.modules import download_dispatcher
        from tests.test_agent_kernel_browser import _chromium_executable, sync_playwright

        if sync_playwright is None:
            self.skipTest("未安装 Playwright")
        from playwright.sync_api import expect

        headers = self._headers()
        unknown_id, failed_id = (
            self._attention(f"待核对批次-{number}") for number in (1, 2)
        )
        for number, request_id in enumerate((unknown_id, failed_id), start=1):
            download_requests_repo.update_download_request(
                request_id, source_value=f"magnet:?xt=urn:btih:{number:040x}",
            )
        receipts = []
        delivery = "full"

        def submit(row, **_options):
            if row["title"].startswith("已受理"):
                return {"ok": True, "task_id": row["source_value"][-40:]}
            if row["title"] in {"待核对批次-2", "明确拒绝单条"}:
                return {"ok": False, "error": "下载器明确拒绝"}
            raise TimeoutError("下载器已接受，但回执超时")

        def route_request(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc != "testserver":
                route.abort()
                return
            if url.path == "/api/downloads/overview":
                route.fulfill(json={"qb": {"tasks": []}})
                return
            response = self.client.request(
                request.method, url.path + (f"?{url.query}" if url.query else ""),
                content=request.post_data_buffer, headers={
                    **headers, "Content-Type": request.headers.get("content-type", "application/json"),
                },
            )
            if url.path.endswith("/resubmit"):
                receipts.append((response.status_code, response.json()))
                if delivery == "truncated":
                    route.fulfill(status=response.status_code, body=response.content[:len(response.content) // 2],
                                  content_type="application/json")
                    return
                if delivery == "gateway":
                    route.fulfill(status=502, json={"error": "网关无法读取响应"})
                    return
            route.fulfill(status=response.status_code, body=response.content,
                          content_type=response.headers.get("content-type"))

        with (
            patch.dict(os.environ, {"QB_URL": "http://qb.invalid"}),
            patch.object(download_dispatcher, "_submit_qb", side_effect=submit) as submit_qb,
            sync_playwright() as playwright,
        ):
            executable = _chromium_executable(playwright)
            if executable is None:
                self.skipTest("未找到 Chromium")
            browser = playwright.chromium.launch(
                executable_path=executable, headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking"],
            )
            try:
                context = browser.new_context(viewport={"width": 390, "height": 860},
                                              service_workers="block")
                context.route("**/*", route_request)
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                page.set_default_timeout(3000)
                page.goto("http://testserver/downloads?view=issues", wait_until="domcontentloaded")
                page.locator("#issueSelectAll").check()
                page.locator("#issueBulkQb").click()
                page.locator("#appConfirmSubmit").click()
                expect(page.locator("#appMessageModal")).to_be_visible()
                (status, receipt), = receipts
                self.assertEqual(status, 200)
                items = {item["source_request_id"]: item for item in receipt["items"]}
                successor = items[unknown_id]["request_id"]
                row = assert_present(download_requests_repo.get_download_request(successor))
                self.assertEqual(row["qb_status"], "outcome_unknown")
                self.assertEqual(submit_qb.call_count, 2)
                with self.subTest(surface="HTTP"):
                    self.assertEqual(items[unknown_id]["outcome"], "manual_review")
                    self.assertEqual(items[unknown_id]["unknown_targets"], ["qb"])
                    self.assertEqual(items[failed_id]["outcome"], "failed")
                    self.assertEqual((receipt["review_required"], receipt["failed"]), (1, 1))
                with self.subTest(surface="Chromium"):
                    expect(page.locator("#appMessageTitle")).to_have_text("批量重新提交待核对")
                    expect(page.locator("#appMessageText")).to_contain_text("待核对 1 条 · 失败 1 条")
                    expect(page.locator("#appMessageText")).to_contain_text(f"请求 #{successor}")
                    page.locator("#appMessageClose").click()
                    expect(page.locator(f'[data-issue-id="{successor}"] [data-issue-resubmit="qb"]')).to_be_disabled()
                    expect(page.locator(f'[data-issue-id="{unknown_id}"] [data-issue-select]')).not_to_be_checked()

                blocked = self.client.post(
                    "/api/downloads/issues/batch/resubmit", headers=headers,
                    json={"request_ids": [successor], "target": "qb"},
                )
                self.assertEqual(blocked.json()["skipped"], 1)
                self.assertEqual(submit_qb.call_count, 2)

                single_id = self._attention("待核对单条")
                page.locator("#refreshBtn").click()
                page.locator(f'[data-issue-id="{single_id}"] [data-issue-resubmit="qb"]').click()
                page.locator("#appConfirmSubmit").click()
                expect(page.locator("#appMessageTitle")).to_have_text("重新下载结果待核对")
                single_status, single_receipt = receipts[-1]
                self.assertEqual(single_status, 502)
                self.assertTrue(single_receipt["review_required"])
                expect(page.locator("#appMessageText")).to_contain_text(f"请求 #{single_receipt['request_id']}")
                self.assertEqual(submit_qb.call_count, 3)
                page.locator("#appMessageClose").click()

                for number, (batch, delivery) in enumerate((
                    (False, "truncated"), (True, "truncated"), (False, "gateway"), (True, "gateway"),
                ), start=10):
                    request_id = self._attention(f"已受理-{number}")
                    download_requests_repo.update_download_request(
                        request_id, source_value=f"magnet:?xt=urn:btih:{number:040x}",
                    )
                    page.locator("#refreshBtn").click()
                    source = page.locator(f'[data-issue-id="{request_id}"]')
                    if batch:
                        for checked in page.locator('#issueList [data-issue-select]:checked').all():
                            checked.uncheck()
                        source.locator('[data-issue-select]').check()
                        page.locator("#issueBulkQb").click()
                    else:
                        source.locator('[data-issue-resubmit="qb"]').click()
                    page.locator("#appConfirmSubmit").click()
                    expect(page.locator("#appMessageModal")).to_be_visible()
                    title = page.locator("#appMessageTitle").inner_text()
                    message = page.locator("#appMessageText").inner_text()
                    page.locator("#appMessageClose").click()

                    actual_status, actual_receipt = receipts[-1]
                    self.assertEqual(actual_status, 200)
                    accepted = actual_receipt["items"][0] if batch else actual_receipt
                    row = assert_present(download_requests_repo.get_download_request(accepted["request_id"]))
                    self.assertEqual(row["qb_status"], "submitted")
                    with self.subTest(batch=batch, delivery=delivery):
                        self.assertIn("待核对", title)
                        self.assertIn("刷新待处理列表", message)
                self.assertEqual(submit_qb.call_count, 7)

                delivery = "full"
                rejected_id = self._attention("明确拒绝单条")
                download_requests_repo.update_download_request(
                    rejected_id, source_value=f"magnet:?xt=urn:btih:{20:040x}",
                )
                page.locator("#refreshBtn").click()
                page.locator(f'[data-issue-id="{rejected_id}"] [data-issue-resubmit="qb"]').click()
                page.locator("#appConfirmSubmit").click()
                expect(page.locator("#appMessageTitle")).to_have_text("重新下载失败")
                expect(page.locator("#appMessageText")).to_contain_text("下载器明确拒绝")
                self.assertEqual(receipts[-1][0], 502)
                self.assertEqual(submit_qb.call_count, 8)
            finally:
                browser.close()

    def test_batch_endpoints_validate_ids_and_target_before_processing(self):
        headers = self._headers()
        cases = (
            ("/api/downloads/issues/batch/clear", {"request_ids": []}, "至少选择一条记录"),
            ("/api/downloads/logs/batch/clear", {"log_ids": [True]}, "记录 ID 格式无效"),
            (
                "/api/downloads/issues/batch/resubmit",
                {"request_ids": [1], "target": "invalid"},
                "下载目标无效",
            ),
            (
                "/api/downloads/issues/batch/clear",
                {"request_ids": list(range(1, 102))},
                "单次最多操作 100 条记录",
            ),
        )
        for path, body, message in cases:
            with self.subTest(path=path, message=message):
                response = self.client.post(path, headers=headers, json=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], message)
