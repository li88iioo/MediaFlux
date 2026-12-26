"""分享转存必须使用与普通下载一致的持久认领和迟到结果收尾合同。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import unittest
from collections.abc import Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, PropertyMock, patch

import pytest

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.clients.guangya import GuangYaClient
from app.modules.share_transfer import (
    ShareTransferAccountChanged,
    ShareTransferPreviewStore,
    accept_share_request,
    create_share_request,
    execute_share_request,
)
from tests.support import isolated_test_database
from tests.test_telegram_guangya_share import FakeShareClient


@pytest.mark.parametrize("stage,expected_status", [
    ("before_create", "failed"),
    ("after_create", "failed"),
    ("during_create", "manual_review"),
    ("before_restore_without_staging", "failed"),
    ("raw_initialization", "failed"),
    ("during_restore", "manual_review"),
])
def test_cancelled_share_finalizes_request_and_preserves_staging(stage, expected_status):
    from app.agent.kernel.state_types import CancellationToken

    token = CancellationToken()
    client = StagingShareClient()
    store = ShareTransferPreviewStore()
    preview = store.create(client.inspected, "chat", "user",
                           credential_generation=client.credential_generation, account_key=client.share_account_key())
    original_create, original_restore = client.create_dir, client.restore_share

    def create(name: str, parent_id: str = "0", *, before_write: Callable[[], None] | None = None) -> str:
        directory_id = original_create(name, parent_id, before_write=before_write)
        if stage in {"after_create", "during_create"}:
            token.cancel()
        if stage == "during_create":
            token.raise_if_cancelled()
        return directory_id

    def restore(access_token: str, file_ids: list[str], target_dir_id: str, *,
                cancel_check: Callable[[], None] | None = None) -> dict[str, bool | int | str]:
        result = original_restore(access_token, file_ids, target_dir_id, cancel_check=cancel_check)
        if stage == "during_restore":
            token.cancel()
            token.raise_if_cancelled()
        return result

    def list_dir(parent_id: str = "0") -> list[SimpleNamespace]:
        if stage == "before_create":
            token.cancel()
        return StagingShareClient.list_dir(client, parent_id)

    def get(_key, _default=""):
        if stage == "before_restore_without_staging":
            token.cancel()
            return ""
        return "archive"

    client.create_dir, client.restore_share, client.list_dir = create, restore, list_dir
    raw = Mock()
    if stage == "raw_initialization":
        class RefreshCancelled:
            @property
            def raw(self) -> Mock:
                token.cancel()
                return raw

        adapter = RefreshCancelled()

        def restore_after_refresh(access_token: str, file_ids: list[str], target_dir_id: str, *,
                                  cancel_check: Callable[[], None] | None = None) -> dict[str, bool | int | str]:
            return GuangYaClient.restore_share(cast(GuangYaClient, adapter), access_token,
                file_ids, target_dir_id, cancel_check=cancel_check)

        client.restore_share = restore_after_refresh
    with isolated_test_database(), patch("app.modules.share_transfer.get", side_effect=get), patch(
        "app.modules.download_tracker.get_download_tracker", return_value=Mock()
    ) as tracker:
        with pytest.raises(asyncio.CancelledError):
            create_share_request(preview, ["file-1"], "target", "chat", user_id="user",
                store=store, client=cast(GuangYaClient, client), cancel_check=token.raise_if_cancelled)
        with db.get_conn() as conn:
            row = conn.execute("SELECT * FROM download_requests WHERE kind='guangya_share'").fetchone()
        assert row is not None
        assert row["status"] == row["gy_status"] == expected_status
        assert len(client.restore_calls) == (1 if stage == "during_restore" else 0)
        assert len(client.create_dir_calls) == (0 if stage in {"before_create", "before_restore_without_staging"} else 1)
        if stage in {"after_create", "raw_initialization", "during_restore"}:
            assert row["gy_target_dir"] == "staging-target"
            assert row["gy_isolated"] == 1
        else:
            assert row["gy_target_dir"] == "target"
        if stage != "before_restore_without_staging":
            assert row["gy_staging_parent_dir"] == "target"
            assert row["gy_staging_name"]
            assert row["gy_staging_cleanup_status"] == ("" if stage == "before_create" else "retained")
        tracker.return_value.reload.assert_not_called()
        if stage == "raw_initialization":
            raw.share_restore.assert_not_called()
        db.init_db()
        restored = download_requests_repo.get_download_request(row["id"])
        assert restored is not None
        assert restored["status"] == expected_status
        assert restored["gy_staging_name"] == row["gy_staging_name"]
        if stage == "after_create":
            retried = create_share_request(preview, ["file-1"], "target", "chat", user_id="user",
                store=store, client=cast(GuangYaClient, client))
            assert retried["success"] and retried["retried"]
            assert retried["request_id"] == row["id"]
            assert len(client.create_dir_calls) == len(client.restore_calls) == 1
        if expected_status == "manual_review":
            duplicate = create_share_request(preview, ["file-1"], "target", "chat", user_id="user",
                store=store, client=cast(GuangYaClient, client))
            assert duplicate["duplicate"] and duplicate["status"] == "manual_review"
            assert len(client.restore_calls) == (1 if stage == "during_restore" else 0)


def test_share_cancel_after_known_acceptance_preserves_completed_result():
    from app.agent.kernel.state_types import CancellationToken

    token = CancellationToken()
    client = FakeShareClient()
    store = ShareTransferPreviewStore()
    preview = store.create(client.inspected, "chat", "user",
                           credential_generation=client.credential_generation, account_key=client.share_account_key())
    actual = client.restore_share

    def restore(access_token: str, file_ids: list[str], target_dir_id: str, *,
                cancel_check: Callable[[], None] | None = None) -> dict[str, bool | int | str]:
        result = actual(access_token, file_ids, target_dir_id, cancel_check=cancel_check)
        token.cancel()
        return result

    client.restore_share = restore
    with isolated_test_database(), patch("app.modules.share_transfer.get", return_value="archive"), patch(
        "app.modules.download_tracker.get_download_tracker", return_value=Mock()
    ) as tracker:
        result = create_share_request(preview, ["file-1"], "target", "chat", user_id="user",
            store=store, client=cast(GuangYaClient, client), cancel_check=token.raise_if_cancelled)
        assert result["success"] and result["status"] == "completed" and token.cancelled
        tracker.return_value.reload.assert_called_once()


class StagingShareClient(FakeShareClient):
    def file_info(self, file_id):
        return next((SimpleNamespace(file_id=file_id, name=name, parent_id=parent, is_dir=True)
                     for name, parent in self.create_dir_calls if file_id == f"staging-{parent}"), None)

    def list_dir(self, parent_id="0"):
        return [] if self.file_info(parent_id) else super().list_dir(parent_id)


@pytest.mark.parametrize("change", [
    "none", "moved", "renamed", "replacement", "not_directory", "nonempty", "unreadable", "moved_during_read",
])
def test_retry_only_restores_into_the_same_empty_staging_directory(change):
    client = StagingShareClient()
    first_attempt = True
    original_restore = client.restore_share

    def restore(access_token, file_ids, target_dir_id, *, cancel_check=None):
        nonlocal first_attempt
        if first_attempt:
            first_attempt = False
            return {"success": False, "retry_safe": True}
        return original_restore(access_token, file_ids, target_dir_id, cancel_check=cancel_check)

    client.restore_share = restore
    with isolated_test_database(), patch("app.modules.share_transfer.get", return_value="archive"), patch(
        "app.modules.download_tracker.get_download_tracker"
    ) as tracker:
        def submit():
            store = ShareTransferPreviewStore()
            preview = store.create(client.inspected, "chat", "user",
                                   credential_generation=0, account_key=client.share_account_key())
            return create_share_request(preview, ["file-1"], "target", "chat", user_id="user",
                                        client=cast(GuangYaClient, client), store=store)

        first = submit()
        assert first["status"] == "failed"
        row = download_requests_repo.get_download_request(first["request_id"])
        assert row is not None
        staging = client.file_info(row["gy_target_dir"])
        assert staging is not None
        if change == "moved":
            staging.parent_id = "other"
        elif change == "renamed":
            staging.name = "我的资料"
        elif change == "not_directory":
            staging.is_dir = False
        elif change == "replacement":
            staging.file_id = "different-id"
        client.file_info = Mock(return_value=staging)
        if change == "nonempty":
            client.list_dir = Mock(return_value=[SimpleNamespace(file_id="unrelated-file")])
        elif change == "unreadable":
            client.list_dir = Mock(side_effect=OSError("directory unavailable"))
        elif change == "moved_during_read":
            def move_during_read(_parent):
                staging.parent_id = "other"
                return []

            client.list_dir = Mock(side_effect=move_during_read)

        retried = submit()
        final = download_requests_repo.get_download_request(first["request_id"])
        assert final is not None
        assert retried["request_id"] == first["request_id"]
        assert final["gy_target_dir"] == row["gy_target_dir"]
        assert len(client.create_dir_calls) == 1
        if change == "none":
            assert retried["status"] == final["status"] == "completed"
            assert len(client.restore_calls) == tracker.return_value.reload.call_count == 1
        else:
            assert retried["status"] == final["status"] == "manual_review"
            assert final["gy_staging_cleanup_status"] == "retained"
            assert submit()["duplicate"]
            assert len(client.restore_calls) == tracker.return_value.reload.call_count == 0


class LifecycleShareClient(StagingShareClient, Mock):
    """保留共享替身行为，以真实客户端 spec 约束测试 Mock。"""

    def __init__(self):
        Mock.__init__(self, spec=GuangYaClient)
        FakeShareClient.__init__(self)


class ShareTransferSubmissionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        self.store = ShareTransferPreviewStore()
        self.client = LifecycleShareClient()
        self.preview = self.store.create(
            self.client.inspected, "chat", "user", credential_generation=self.client.credential_generation,
            account_key=self.client.share_account_key(),
        )
        self.enterContext(
            patch("app.modules.share_transfer.get", return_value="archive")
        )
        self.tracker = self.enterContext(
            patch(
                "app.modules.download_tracker.get_download_tracker", return_value=Mock()
            )
        ).return_value

    def submit(self, *, injected=True):
        return create_share_request(
            self.preview,
            ["file-1"],
            "target",
            "chat",
            user_id="user",
            store=self.store,
            client=self.client if injected else None,
        )

    @staticmethod
    def request():
        with db.get_conn() as conn:
            return conn.execute(
                "SELECT * FROM download_requests WHERE kind='guangya_share'"
            ).fetchone()

    def test_native_prepare_is_read_only_and_cold_confirmation_uses_frozen_files(self):
        from app.modules.share_transfer import prepare_share_transfer, submit_prepared_share_transfer
        from tests.test_telegram_guangya_share import SHARE_URL, SECRET_TOKEN, SIGNED_URL, inspected_payload
        import json

        self.client.inspected = inspected_payload(201)
        prepared = prepare_share_transfer(SHARE_URL, ["file-201", "file-1", "file-201"],
                                         "chat", "user", client=self.client, store=self.store)
        self.assertEqual(self.client.restore_calls, [])
        self.assertIsNone(self.request())
        self.assertNotIn(SECRET_TOKEN, json.dumps(prepared))
        self.assertNotIn(SIGNED_URL, json.dumps(prepared))
        self.assertEqual([f["id"] for f in prepared["snapshot"]["files"]], ["file-1", "file-201"])
        result = submit_prepared_share_transfer(prepared["snapshot"], "chat", user_id="user",
                                               client=self.client, store=ShareTransferPreviewStore())
        self.assertTrue(result["success"])
        self.assertEqual(self.client.restore_calls[0][1], ["file-1", "file-201"])
        self.assertEqual(result["request"]["request_number"], result["request_id"])
        self.assertEqual(self.client.inspect_calls, [SHARE_URL, SHARE_URL])

    def test_native_confirmation_rejects_foreign_owner_and_file_or_target_drift(self):
        from app.modules.share_transfer import prepare_share_transfer, submit_prepared_share_transfer
        from tests.test_telegram_guangya_share import SHARE_URL
        from copy import deepcopy

        prepared = prepare_share_transfer(SHARE_URL, ["file-1"], "chat", "user",
                                         client=self.client, store=self.store)["snapshot"]
        original = deepcopy(self.client.inspected)
        for change in ("owner", "file", "target"):
            with self.subTest(change=change):
                self.client.inspected = deepcopy(original)
                if change == "file":
                    self.client.inspected["files"][0]["size"] += 1
                with patch("app.modules.share_transfer.get", return_value="changed" if change == "target" else "archive"):
                    with self.assertRaises(ValueError):
                        submit_prepared_share_transfer(prepared, "other" if change == "owner" else "chat", user_id="user",
                                                       client=self.client, store=ShareTransferPreviewStore())
                self.assertEqual(self.client.restore_calls, [])
                self.assertIsNone(self.request())

    def test_native_unknown_receipt_is_not_replayed_by_new_previews(self):
        from app.modules.share_transfer import prepare_share_transfer, submit_prepared_share_transfer
        from tests.test_telegram_guangya_share import SHARE_URL

        self.client.restore_share = Mock(return_value={"success": False, "retry_safe": False})
        first = prepare_share_transfer(SHARE_URL, ["file-1"], "chat", "user", client=self.client, store=self.store)
        one = submit_prepared_share_transfer(first["snapshot"], "chat", user_id="user", client=self.client, store=self.store)
        two = submit_prepared_share_transfer(first["snapshot"], "chat", user_id="user", client=self.client, store=ShareTransferPreviewStore())
        self.assertEqual((one["status"], two["status"]), ("manual_review", "manual_review"))
        self.assertFalse(two["success"])
        self.assertFalse(two["accepted"])
        self.assertTrue(two["duplicate"])
        self.assertEqual(one["request_id"], two["request_id"])
        self.client.restore_share.assert_called_once()

    def test_request_is_durably_claimed_before_first_provider_write(self):
        observed = []
        actual = self.client.create_dir

        def create(name, parent_id="0", *, before_write=None):
            row = self.request()
            observed.append((row["status"], row["gy_status"], row["targets"]))
            return actual(name, parent_id, before_write=before_write)

        self.client.create_dir = create
        result = self.submit()
        self.assertTrue(result["success"])
        self.assertEqual(observed, [("submitting", "submitting", "guangya")])

    def test_account_switch_between_directory_lookup_and_creation_stops_before_write(self):
        def list_dir(parent_id="0"):
            self.client.credential_generation += 1
            return []

        self.client.list_dir = list_dir
        with self.assertRaises(ShareTransferAccountChanged):
            self.submit()
        self.assertEqual(self.client.create_dir_calls, [])
        self.assertEqual(self.client.restore_calls, [])
        self.assertEqual(self.request()["status"], "failed")

    def test_account_switch_after_directory_creation_stops_restore_and_retains_staging(self):
        actual = self.client.create_dir

        def create(*args, **kwargs):
            directory_id = actual(*args, **kwargs)
            self.client.credential_generation += 1
            return directory_id

        self.client.create_dir = create
        with self.assertRaises(ShareTransferAccountChanged):
            self.submit()
        row = self.request()
        self.assertEqual((row["status"], row["gy_target_dir"], row["gy_staging_cleanup_status"]),
                         ("failed", "staging-target", "retained"))
        self.assertEqual(len(self.client.create_dir_calls), 1)
        self.assertEqual(self.client.restore_calls, [])

    def test_recovered_or_cancelled_request_rejects_late_success_and_followup(self):
        for status in ("manual_review", "cancelled", "resubmitted"):
            with self.subTest(status=status):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM download_log")
                    conn.execute("DELETE FROM download_request_keys")
                    conn.execute("DELETE FROM download_requests")
                self.tracker.reset_mock()

                def complete_after_recovery(*args, **kwargs):
                    row = self.request()
                    download_requests_repo.update_download_request(
                        row["id"],
                        status=status,
                        gy_status=status,
                        error="recovered-owner",
                    )
                    return {"success": True}

                self.client.restore_share = complete_after_recovery
                result = self.submit()
                row = self.request()
                self.assertEqual(row["status"], status)
                self.assertEqual(row["gy_status"], status)
                self.assertEqual(row["error"], "recovered-owner")
                self.assertFalse(result["success"])
                self.assertEqual(result["status"], status)
                self.tracker.reload.assert_not_called()

    def test_client_preparation_failure_is_retryable_without_unknown_cloud_result(self):
        with patch(
            "app.modules.share_transfer.GuangYaClient",
            side_effect=OSError("isolated client startup failure"),
        ):
            first = self.submit(injected=False)
        self.assertFalse(first["success"])
        self.assertEqual(first["status"], "failed")
        self.assertEqual(self.request()["status"], "failed")
        self.assertEqual(self.client.restore_calls, [])
        self.tracker.reload.assert_not_called()
        with patch(
            "app.modules.share_transfer.GuangYaClient", return_value=self.client
        ):
            second = self.submit(injected=False)
        self.assertTrue(second["success"])
        self.assertTrue(second["retried"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(len(self.client.restore_calls), 1)
        self.assertEqual(self.client.close_calls, 1)
        third = self.submit()
        self.assertTrue(third["duplicate"])
        self.assertEqual(len(self.client.restore_calls), 1)

    def test_restore_credential_timeout_before_provider_write_can_retry_once(self):
        raw = Mock()
        raw.share_restore.return_value = {"code": 0}
        self.client.restore_share = GuangYaClient.__new__(GuangYaClient).restore_share
        with patch.object(
            GuangYaClient, "raw", new_callable=PropertyMock,
            side_effect=[TimeoutError("credential refresh timed out"), raw],
        ):
            first = self.submit()
            raw.share_restore.assert_not_called()
            self.tracker.reload.assert_not_called()
            self.assertEqual(first["status"], "failed")
            row = self.request()
            self.assertEqual((row["status"], row["gy_status"], row["gy_target_dir"]),
                             ("failed", "failed", "staging-target"))

            second = self.submit()
            self.assertTrue(second["success"] and second["retried"])
            self.assertEqual(second["request_id"], first["request_id"])
            self.assertEqual(len(self.client.create_dir_calls), 1)
            raw.share_restore.assert_called_once()
            self.assertEqual(raw.share_restore.call_args.kwargs["parent_id"], "staging-target")
            self.tracker.reload.assert_called_once()
            self.assertTrue(self.submit()["duplicate"])
            raw.share_restore.assert_called_once()

    def test_retry_reuses_bound_staging_after_auto_organize_is_disabled(self):
        raw = Mock()
        raw.share_restore.return_value = {"code": 0}
        self.client.restore_share = GuangYaClient.__new__(GuangYaClient).restore_share
        with patch.object(GuangYaClient, "raw", new_callable=PropertyMock,
                          side_effect=[TimeoutError("credential refresh timed out"), raw]):
            first = self.submit()
            self.assertEqual(first["status"], "failed")
            with patch("app.modules.share_transfer.get", return_value=""):
                second = self.submit()

        self.assertTrue(second["success"] and second["retried"])
        self.assertEqual(first["request_id"], second["request_id"])
        raw.share_restore.assert_called_once()
        self.assertEqual(raw.share_restore.call_args.kwargs["parent_id"], "staging-target")
        self.assertEqual(len(self.client.create_dir_calls), 1)
        row = self.request()
        self.assertEqual((row["gy_isolated"], row["gy_target_dir"], row["gy_staging_parent_dir"]),
                         (1, "staging-target", "target"))
        self.tracker.reload.assert_called_once()

    def test_delayed_direct_dispatch_cannot_write_after_recovery(self):
        accepted = accept_share_request(self.preview, "chat", user_id="user", selected_ids=["file-1"],
                                        target_id="target", store=self.store)
        assert not isinstance(accepted, dict)
        db.init_db()
        with patch("app.modules.share_transfer.get", return_value=""):
            late = execute_share_request(accepted, client=self.client)
        self.assertEqual(self.client.restore_calls, [])
        self.assertEqual((late["status"], late["request_id"]), ("manual_review", accepted.request_id))
        self.assertEqual(self.request()["status"], "manual_review")
        self.assertEqual(download_requests_repo.list_download_logs(source="guangya_share"), [])

    def test_late_staging_reservation_cannot_change_recovered_request(self):
        recovered = {}

        def recover(_request_id):
            db.init_db()
            recovered.update(self.request())
            return "stale-stage"

        with patch("app.modules.share_transfer._share_staging_name", side_effect=recover):
            result = self.submit()
        self.assertEqual(result["status"], "manual_review")
        self.assertEqual(dict(self.request()), recovered)
        self.assertFalse(self.client.create_dir_calls or self.client.restore_calls)

    def test_late_directory_lookup_cannot_bind_staging_to_a_new_attempt(self):
        claimed = {}

        def retry(*_args):
            row = self.request()
            self.assertTrue(download_requests_repo.finish_share_transfer_request(
                row["id"], attempt=0, success=False, target_dir_id="target",
                target_dir_name="Target", title="Share",
            ))
            self.assertTrue(download_requests_repo.claim_failed_share_transfer_request(
                row["id"], receipt_owner=row["user_id"],
            ))
            claimed.update(self.request())
            return "stale-staging-id"

        with patch("app.modules.share_transfer._find_share_staging_dir", side_effect=retry):
            result = self.submit()
        self.assertTrue(result["duplicate"] and result["accepted"])
        self.assertEqual(dict(self.request()), claimed)
        self.assertFalse(self.client.restore_calls)

    def test_old_claim_cannot_write_or_finish_a_new_retry(self):
        def accept():
            return accept_share_request(self.preview, "chat", user_id="user", selected_ids=["file-1"],
                                        target_id="target", store=self.store)

        first = accept()
        assert not isinstance(first, dict)
        fields = {"target_dir_id": "target", "target_dir_name": "Target", "title": "Share"}
        self.assertTrue(download_requests_repo.finish_share_transfer_request(
            first.request_id, attempt=0, success=False, **fields,
        ))
        retry = accept()
        assert not isinstance(retry, dict)
        self.assertTrue(retry.retried)

        with patch("app.modules.share_transfer.get", return_value=""):
            late = execute_share_request(first, client=self.client)
            self.assertTrue(late["duplicate"] and late["accepted"])
            self.assertEqual(self.client.restore_calls, [])
            self.assertFalse(download_requests_repo.finish_share_transfer_request(
                first.request_id, success=True, attempt=0, **fields,
            ))
            result = execute_share_request(retry, client=self.client)
        self.assertTrue(result["success"] and result["retried"])
        self.assertEqual(result["request_id"], first.request_id)
        self.assertEqual(len(self.client.restore_calls), 1)
        logs = download_requests_repo.list_download_logs(source="guangya_share")
        self.assertEqual([(log["request_id"], log["status"]) for log in logs], [
            (first.request_id, "success"), (first.request_id, "failed"),
        ])

    def test_first_submission_is_visible_to_live_timeout_recovery(self):
        recovered_counts = []

        def complete_after_timeout(*args, **kwargs):
            row = self.request()
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE download_requests SET gy_submitting_at=? WHERE id=?",
                    ("2000-01-01 00:00:00", row["id"]),
                )
            recovered_counts.append(download_requests_repo.recover_stale_submitting_download_requests())
            return {"success": True}

        self.client.restore_share = complete_after_timeout
        result = self.submit()
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "manual_review")
        self.assertEqual(recovered_counts, [1])
        self.assertEqual(download_requests_repo.recover_stale_submitting_download_requests(), 0)
        self.assertEqual(download_requests_repo.list_download_logs(source="guangya_share"), [])
        self.tracker.reload.assert_not_called()

    def test_cancel_during_directory_creation_stops_before_restore(self):
        actual = self.client.create_dir

        def create_after_cancel(*args, **kwargs):
            target = actual(*args, **kwargs)
            download_requests_repo.update_download_request(
                self.request()["id"], status="cancelled", gy_status="cancelled"
            )
            return target

        self.client.create_dir = create_after_cancel
        result = self.submit()
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(result["success"])
        self.assertEqual(self.client.restore_calls, [])
        self.tracker.reload.assert_not_called()

    def test_concurrent_repeat_does_not_acquire_or_finish_first_submission(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        entered, release = threading.Event(), threading.Event()
        actual = self.client.restore_share

        def blocked_restore(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release timeout")
            return actual(*args, **kwargs)

        self.client.restore_share = blocked_restore
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.submit)
            try:
                self.assertTrue(entered.wait(5))
                duplicate = self.submit()
                self.assertTrue(duplicate["duplicate"])
                self.assertTrue(duplicate["accepted"])
                self.assertFalse(duplicate["success"])
                self.assertEqual(duplicate["status"], "submitting")
                self.tracker.reload.assert_not_called()
            finally:
                release.set()
            completed = first.result(timeout=5)
        self.assertEqual(completed["request_id"], duplicate["request_id"])
        self.assertTrue(completed["success"])
        self.assertEqual(len(self.client.restore_calls), 1)
        self.tracker.reload.assert_called_once()

    def test_creation_claim_failure_rolls_back_request_and_key_together(self):
        with patch(
            "app.repositories.download_requests._claim_download_request_conn",
            side_effect=RuntimeError("claim failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "claim failure"):
                self.submit()
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM download_request_keys").fetchone()[
                    0
                ],
                0,
            )
        self.assertEqual(self.client.restore_calls, [])

    def test_log_insert_failure_preserves_finalization_and_prevents_repeat_finish(self):
        request_id, _ = download_requests_repo.create_share_transfer_request("atomic-log", title="atomic")
        fields = dict(
            success=True,
            target_dir_id="target",
            target_dir_name="target",
            title="atomic",
        )
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_share_log BEFORE INSERT ON download_log BEGIN SELECT RAISE(ABORT,'injected log failure'); END"
            )
        self.assertTrue(download_requests_repo.finish_share_transfer_request(request_id, attempt=0, **fields))
        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result["status"], "completed")
        self.assertEqual(get_download_request_result["gy_status"], "completed")
        self.assertEqual(get_download_request_result["gy_target_dir"], "target")
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER reject_share_log")
        self.assertFalse(download_requests_repo.finish_share_transfer_request(request_id, attempt=0, **fields))
        self.assertEqual(download_requests_repo.list_download_logs(source="guangya_share"), [])

    def test_legacy_pending_duplicate_and_boot_recovery_do_not_replay(self):
        legacy_identity = {"chat": "chat\x1fuser", "files": ["file-1"], "share": "demo123", "target": "target"}
        key = hashlib.sha256(json.dumps(legacy_identity, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        legacy, _ = download_requests_repo.create_download_request(key, "guangya_share", title="legacy")
        regular, _ = download_requests_repo.create_download_request("ordinary-pending", "magnet")
        receipt = self.submit()
        self.assertEqual(receipt["status"], "manual_review")
        self.assertIn("原光鸭账号无法核对", receipt["error"])
        self.assertIsNone(receipt["request_id"])
        self.assertEqual(self.request()["status"], "pending")
        self.assertEqual(self.client.restore_calls, [])
        db.init_db()
        self.assertEqual(self.submit()["status"], "manual_review")
        get_download_request_result_2 = download_requests_repo.get_download_request(regular)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2["status"], "pending")
        get_download_request_result_4 = download_requests_repo.get_download_request(legacy)
        assert get_download_request_result_4 is not None
        recovered = dict(get_download_request_result_4)
        db.init_db()
        get_download_request_result_5 = download_requests_repo.get_download_request(legacy)
        assert get_download_request_result_5 is not None
        self.assertEqual(dict(get_download_request_result_5), recovered)
        self.assertEqual(self.client.restore_calls, [])
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_request_keys").fetchone()[0], 2)

    def test_retry_claim_after_log_clear_is_atomic_and_cannot_reset_after_second_failure(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        request_id, _ = download_requests_repo.create_share_transfer_request(
            "retry-race", title="Share", receipt_owner="originating-session",
        )

        def finish(attempt):
            return download_requests_repo.finish_share_transfer_request(
                request_id, attempt=attempt, success=False, target_dir_id="target", target_dir_name="Target", title="Share",
            )

        self.assertTrue(finish(0))
        self.assertEqual(self.request()["share_retry_count"], 0)
        self.assertFalse(download_requests_repo.claim_failed_share_transfer_request(
            request_id, receipt_owner="different-session",
        ))
        logs = [row["id"] for row in download_requests_repo.list_download_logs(source="guangya_share")]
        self.assertEqual(download_requests_repo.delete_download_logs(logs), logs)
        barrier = threading.Barrier(6)

        def claim():
            barrier.wait(timeout=5)
            return download_requests_repo.claim_failed_share_transfer_request(request_id, receipt_owner="originating-session")

        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(lambda _: claim(), range(6)))
        self.assertEqual(sum(claimed), 1)
        self.assertEqual(self.request()["share_retry_count"], 1)
        self.assertEqual((self.request()["status"], self.request()["gy_status"]), ("submitting", "submitting"))
        self.assertTrue(finish(1))
        logs = [row["id"] for row in download_requests_repo.list_download_logs(source="guangya_share")]
        download_requests_repo.delete_download_logs(logs)
        db.init_db()
        self.assertEqual(self.request()["share_retry_count"], 1)
        self.assertFalse(download_requests_repo.claim_failed_share_transfer_request(
            request_id, receipt_owner="originating-session",
        ))

    def test_retry_requires_both_request_and_provider_to_be_definitely_failed(self):
        for status, gy_status in (("failed", "manual_review"), ("manual_review", "failed"),
                                  ("failed", "submitting"), ("failed", "")):
            with self.subTest(status=status, gy_status=gy_status):
                request_id, _ = download_requests_repo.create_share_transfer_request(f"unsafe-{status}-{gy_status}", title="Share")
                download_requests_repo.update_download_request(request_id, status=status, gy_status=gy_status)
                self.assertFalse(download_requests_repo.claim_failed_share_transfer_request(request_id))
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual((row["status"], row["gy_status"], row["share_retry_count"]),
                                 (status, gy_status, 0))


class ShareRetryCountMigrationTests(unittest.TestCase):
    def test_upgrade_preserves_retry_budget_and_unknown_states_across_cleanup_and_restart(self):
        cases = (
            ("first-failed", "failed", "failed", 1, 0, True),
            ("retried-failed", "failed", "failed", 2, 1, False),
            ("many-failed", "failed", "failed", 3, 1, False),
            ("missing-failed", "failed", "failed", 0, 1, False),
            ("first-submitting", "submitting", "submitting", 0, 0, False),
            ("retry-submitting", "submitting", "submitting", 1, 1, False),
            ("legacy-pending", "pending", "", 1, 1, False),
            ("uncertain", "manual_review", "manual_review", 1, 0, False),
            ("provider-uncertain", "failed", "manual_review", 1, 0, False),
            ("completed", "completed", "completed", 1, 0, False),
        )
        for version in (40, 0):
            with self.subTest(version=version), isolated_test_database():
                requests = []
                for key, status, gy_status, logs, retry_count, retryable in cases:
                    request_id, _ = download_requests_repo.create_share_transfer_request(key, title=key)
                    download_requests_repo.update_download_request(request_id, status=status, gy_status=gy_status)
                    for _ in range(logs):
                        download_requests_repo.add_download_log("guangya_share", title=key, status="failed", request_id=request_id)
                    # 其他来源的日志不能充当分享重试证据。
                    download_requests_repo.add_download_log("qb", title=key, request_id=request_id)
                    requests.append((request_id, status, gy_status, retry_count, retryable))
                regular, _ = download_requests_repo.create_download_request("ordinary", "magnet")
                original_logs = [dict(row) for row in download_requests_repo.list_download_logs(limit=100)]
                with db.get_conn() as conn:
                    conn.execute("ALTER TABLE download_requests DROP COLUMN share_retry_count")
                    conn.execute(f"PRAGMA user_version={version}")
                db.init_db()
                for request_id, status, gy_status, retry_count, _ in requests:
                    row = download_requests_repo.get_download_request(request_id)
                    assert row is not None
                    self.assertEqual(row["share_retry_count"], retry_count)
                    if status in {"pending", "submitting"}:
                        self.assertEqual((row["status"], row["gy_status"]), ("manual_review", "manual_review"))
                    else:
                        self.assertEqual((row["status"], row["gy_status"]), (status, gy_status))
                self.assertEqual([dict(row) for row in download_requests_repo.list_download_logs(limit=100)], original_logs)
                ordinary = download_requests_repo.get_download_request(regular)
                assert ordinary is not None
                self.assertEqual((ordinary["status"], ordinary["share_retry_count"]), ("pending", 0))
                with db.get_conn() as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                download_requests_repo.delete_download_logs([row["id"] for row in original_logs])
                db.init_db()
                for request_id, _, _, retry_count, retryable in requests:
                    row = download_requests_repo.get_download_request(request_id)
                    assert row is not None
                    self.assertEqual(row["share_retry_count"], retry_count)
                    self.assertEqual(download_requests_repo.claim_failed_share_transfer_request(request_id), retryable)


class ShareTransferProcessRestoreTests(unittest.TestCase):
    def test_exit_during_provider_write_and_zip_restore_keep_manual_gate(self):
        import subprocess
        import sys
        from pathlib import Path

        from app.modules import backup
        from tests.test_ten_pass_process_restore_audit import runtime_paths

        with isolated_test_database("mediaflux.db") as path:
            paths = runtime_paths(path)
            script = r"""
import tests
import os, sys, socket
from pathlib import Path
from unittest.mock import patch
from app import database as db
from app.modules.share_transfer import ShareTransferPreviewStore, create_share_request
from tests.test_telegram_guangya_share import FakeShareClient
socket.socket.connect = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network forbidden"))
db.configure_database(sys.argv[1], test_mode=True)
db.init_db()
client = FakeShareClient()
store = ShareTransferPreviewStore()
preview = store.create(client.inspected, "chat", "user", credential_generation=client.credential_generation,
                       account_key=client.share_account_key())
def accepted_then_exit(*args, **kwargs):
 kwargs["cancel_check"]()
 Path(sys.argv[1]).with_suffix(".cloud-marker").write_text("accepted-once")
 os._exit(29)
client.restore_share = accepted_then_exit
with patch("app.modules.share_transfer.get", return_value="archive"):
 create_share_request(preview, ["file-1"], "target", "chat", user_id="user", store=store, client=client)
raise AssertionError("provider window not reached")
"""
            child = subprocess.run(
                [sys.executable, "-c", script, str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(child.returncode, 29, child.stderr)
            self.assertEqual(
                Path(path).with_suffix(".cloud-marker").read_text(), "accepted-once"
            )
            with db.get_conn() as conn:
                row = conn.execute("SELECT * FROM download_requests").fetchone()
                request_id = row["id"]
                self.assertEqual(
                    (row["status"], row["gy_status"]), ("submitting", "submitting")
                )
                self.assertEqual(row["gy_target_dir"], "staging-target")
            archive = backup.create_backup(paths, reason="share-interrupted")
            backup.verify_backup(archive)
            db.init_db()
            get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
            assert get_download_request_result_3 is not None
            self.assertEqual(
                get_download_request_result_3["status"], "manual_review"
            )
            download_requests_repo.update_download_request(
                request_id, status="cancelled", gy_status="cancelled"
            )
            backup.restore_backup(paths, archive)
            db.init_db()
            recovered_row = download_requests_repo.get_download_request(request_id)
            assert recovered_row is not None
            recovered = dict(recovered_row)
            self.assertEqual(recovered["status"], "manual_review")
            self.assertEqual(recovered["gy_target_dir"], "staging-target")
            self.assertFalse(download_requests_repo.claim_failed_share_transfer_request(
                request_id, receipt_owner=recovered["user_id"],
            ))
            self.assertFalse(
                download_requests_repo.finish_share_transfer_request(
                    request_id, attempt=0,
                    success=True,
                    target_dir_id="target",
                    target_dir_name="target",
                    title="late",
                )
            )
            client = LifecycleShareClient()
            store = ShareTransferPreviewStore()
            preview = store.create(client.inspected, "chat", "user", credential_generation=client.credential_generation,
                                   account_key=client.share_account_key())
            result = create_share_request(
                preview,
                ["file-1"],
                "target",
                "chat",
                user_id="user",
                store=store,
                client=client,
            )
            self.assertFalse(result["success"])
            self.assertEqual(result["status"], "manual_review")
            self.assertEqual(client.restore_calls, [])
            db.init_db()
            current = download_requests_repo.get_download_request(request_id)
            assert current is not None
            self.assertEqual(dict(current), recovered)
