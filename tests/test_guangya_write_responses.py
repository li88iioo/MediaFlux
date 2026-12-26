"""光鸭 HTTP-200 业务失败必须被写操作识别。"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app.clients.guangya import (
    EmptyDirectoryTimestampChanged,
    GuangYaClient,
    GuangYaFile,
    GuangYaReadRejected,
    GuangYaWriteRejected,
    _validate_write_response,
)


class _Raw:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def fs_rename(self, file_id, new_name):
        self.calls.append((file_id, new_name))
        return self.response


class _Client(GuangYaClient):
    def __init__(self, raw):
        self._test_raw = raw

    @property
    def raw(self):
        return self._test_raw


class GuangYaWriteResponseTests(unittest.TestCase):
    def test_business_code_166_is_rejected(self):
        with self.assertRaises(GuangYaWriteRejected) as caught:
            _validate_write_response(
                {"code": 166, "msg": "名称不可用，请更换后重试"},
                operation="rename",
            )
        self.assertEqual(caught.exception.code, "166")
        self.assertNotIn("名称不可用", str(caught.exception))

    def test_success_shapes_remain_compatible(self):
        for response in (
            None,
            {},
            {"msg": "success"},
            {"msg": "操作成功"},
            {"code": 0},
            {"success": True},
        ):
            with self.subTest(response=response):
                _validate_write_response(response, operation="rename")

    def test_nested_business_failure_is_not_hidden_by_transport_success(self):
        with self.assertRaises(GuangYaWriteRejected) as caught:
            _validate_write_response(
                {"code": 200, "msg": "success", "data": {"code": 166, "msg": "名称不可用"}},
                operation="rename",
            )
        self.assertEqual(caught.exception.code, "166")

    def test_negative_chinese_message_cannot_be_misread_as_success(self):
        for response in (
            {"msg": "操作未成功"},
            {"code": 200, "msg": "复制失败，请稍后重试"},
            {"code": 0, "message": "目标目录不可用"},
        ):
            with (
                self.subTest(response=response),
                self.assertRaises(GuangYaWriteRejected),
            ):
                _validate_write_response(response, operation="copy")

    def test_client_rename_validates_provider_payload(self):
        raw = _Raw({"code": 166, "msg": "名称不可用，请更换后重试"})
        client = _Client(raw)
        with self.assertRaises(GuangYaWriteRejected):
            client.rename("file-1", "changed.mkv")
        self.assertEqual(raw.calls, [("file-1", "changed.mkv")])

        raw.response = {"msg": "success"}
        self.assertTrue(client.rename("file-1", "changed.mkv"))


class GuangYaEmptyDirectoryWriteTests(unittest.TestCase):
    location = ("parent", "Private Series")

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.raw = Mock(spec=["fs_detail", "fs_files", "fs_delete_empty", "fs_delete"])
        self.raw.fs_detail.return_value = self._detail()
        self.raw.fs_files.return_value = {"data": {"list": []}}
        self.raw.fs_delete_empty.return_value = {"code": 0}
        self.raw.fs_delete.return_value = {"code": 0}
        self.client = GuangYaClient(token_file=Path(directory) / "unused.json")
        self.client._raw = self.raw
        self.addCleanup(self.client.close)

    @staticmethod
    def _detail(**fields):
        return {"data": {"fileInfo": {
            "fileId": "dir", "parentId": "parent", "fileName": "Private Series",
            "resType": 2, "utime": 100, **fields,
        }}}

    def test_detail_and_listing_rejections_remain_typed_and_marked_as_unwritten(self):
        response = {"code": 149, "message": "provider-private-value"}
        for method, operation in (("fs_detail", "file_info"), ("fs_files", "list_dir")):
            with self.subTest(operation=operation), patch.object(self.raw, method, return_value=response):
                with self.assertRaises(GuangYaReadRejected) as caught:
                    self.client.delete_empty_directory("dir", expected_updated_at=100)
                error = caught.exception
                self.assertEqual((error.operation, error.code), (operation, "149"))
                self.assertNotIn("provider-private-value", str(error))
                self.assertIs(getattr(error, "provider_write_not_started", None), True)
        self.raw.fs_delete_empty.assert_not_called()
        self.raw.fs_delete.assert_not_called()

    def test_existing_version_mismatch_is_marked_as_unwritten(self):
        self.raw.fs_detail.return_value = self._detail(utime=101)

        with self.assertRaisesRegex(RuntimeError, "目录更新时间已变化，已保留") as caught:
            self.client.delete_empty_directory("dir", expected_updated_at=100)

        self.assertNotIsInstance(caught.exception, EmptyDirectoryTimestampChanged)
        self.assertIs(getattr(caught.exception, "provider_write_not_started", None), True)
        self.raw.fs_detail.assert_called_once_with("dir")
        self.raw.fs_files.assert_not_called()
        self.raw.fs_delete_empty.assert_not_called()
        self.raw.fs_delete.assert_not_called()

    def test_bound_forward_timestamp_exposes_only_the_read_snapshot_to_the_caller(self):
        for atomic in (True, False):
            with self.subTest(atomic=atomic):
                self.raw.reset_mock()
                if not atomic:
                    self.raw.fs_delete_empty = None
                self.raw.fs_detail.side_effect = ([self._detail()] if not atomic else []) + [self._detail(utime=101)]
                with self.assertNoLogs("app.clients.guangya"), self.assertRaises(EmptyDirectoryTimestampChanged) as caught:
                    self.client.delete_empty_directory("dir", expected_updated_at=100, expected_location=self.location)
                error = caught.exception
                self.assertEqual(str(error), "目录更新时间已变化，已保留")
                self.assertEqual(error.current, GuangYaFile(
                    "dir", self.location[1], True, parent_id=self.location[0], updated_at=101,
                ))
                self.assertIs(getattr(error, "provider_write_not_started", None), True)
                self.assertEqual(self.raw.fs_detail.call_count, 1 if atomic else 2)
                self.assertEqual(self.raw.fs_files.call_count, 0 if atomic else 1)
                if atomic:
                    self.raw.fs_delete_empty.assert_not_called()
                self.raw.fs_delete.assert_not_called()

    def test_bound_recheck_rejects_identity_changes_and_other_version_changes(self):
        variants = (
            ({"fileId": "wrong"}, "目录身份或位置已变化", ""),
            ({"parentId": "wrong"}, "目录身份或位置已变化", ""),
            ({"fileName": "wrong"}, "目录身份或位置已变化", ""),
            ({"resType": 1}, "目录状态已变化", ""),
            ({"etag": "late", "utime": 100}, "目录版本已变化", ""),
            ({"etag": "late"}, "目录版本已变化", ""),
            ({"etag": "existing"}, "目录更新时间已变化", "existing"),
            ({"utime": 99}, "目录更新时间已变化", ""),
        )
        self.raw.fs_delete_empty = None
        for fields, message, etag in variants:
            with self.subTest(fields=fields):
                self.raw.reset_mock()
                self.raw.fs_detail.side_effect = [self._detail(etag=etag), self._detail(**({"utime": 101} | fields))]
                with self.assertRaisesRegex(RuntimeError, message) as caught:
                    self.client.delete_empty_directory(
                        "dir", expected_etag=etag, expected_updated_at=100, expected_location=self.location,
                    )

                self.assertNotIsInstance(caught.exception, EmptyDirectoryTimestampChanged)
                self.assertIs(getattr(caught.exception, "provider_write_not_started", None), True)
                self.assertEqual(self.raw.fs_detail.call_count, 2)
                self.raw.fs_files.assert_called_once()
                self.raw.fs_delete.assert_not_called()

    def test_bound_root_location_needs_a_parent_in_the_detail_response(self):
        self.raw.fs_detail.return_value = self._detail(parentId=None)

        with self.assertRaisesRegex(RuntimeError, "目录位置无法核实") as caught:
            self.client.delete_empty_directory("dir", expected_updated_at=100, expected_location=("0", self.location[1]))

        self.assertIs(getattr(caught.exception, "provider_write_not_started", None), True)
        self.raw.fs_files.assert_not_called()
        self.raw.fs_delete_empty.assert_not_called()
        self.raw.fs_delete.assert_not_called()

    def test_atomic_write_keeps_version_guard_and_legacy_nullable_etag(self):
        self.assertTrue(self.client.delete_empty_directory(
            "dir", expected_updated_at=100, expected_location=self.location,
        ))
        self.raw.fs_delete_empty.assert_called_once_with("dir", expected_etag=None, expected_updated_at=100)

        self.raw.reset_mock()
        self.raw.fs_detail.return_value = self._detail(etag="late")
        self.assertTrue(self.client.delete_empty_directory("dir", expected_updated_at=100))
        self.raw.fs_delete_empty.assert_called_once_with("dir", expected_etag=None, expected_updated_at=100)
        self.raw.fs_delete.assert_not_called()

    def test_write_errors_are_neither_marked_nor_retried(self):
        atomic_error = EmptyDirectoryTimestampChanged(GuangYaFile("dir", self.location[1], True, updated_at=101))
        self.raw.fs_delete_empty.side_effect = atomic_error
        with self.assertRaises(EmptyDirectoryTimestampChanged) as atomic:
            self.client.delete_empty_directory("dir", expected_updated_at=100, expected_location=self.location)

        self.assertIs(atomic.exception, atomic_error)
        self.assertFalse(hasattr(atomic_error, "provider_write_not_started"))
        self.raw.fs_delete_empty.assert_called_once()
        self.raw.fs_delete.assert_not_called()

        self.raw.fs_delete_empty = None
        self.raw.fs_delete.side_effect = TimeoutError("write outcome unknown")
        with self.assertRaises(TimeoutError) as fallback:
            self.client.delete_empty_directory("dir", expected_updated_at=100, expected_location=self.location)

        self.assertFalse(hasattr(fallback.exception, "provider_write_not_started"))
        self.raw.fs_delete.assert_called_once_with(["dir"])

    def test_business_failure_receipt_is_not_marked_as_unwritten(self):
        self.raw.fs_delete_empty.return_value = {"code": 409, "message": "version conflict"}

        with self.assertRaisesRegex(RuntimeError, "version conflict") as caught:
            self.client.delete_empty_directory("dir", expected_updated_at=100, expected_location=self.location)

        self.assertFalse(hasattr(caught.exception, "provider_write_not_started"))
        self.assertIsInstance(caught.exception.__cause__, GuangYaWriteRejected)
        self.assertFalse(hasattr(caught.exception.__cause__, "provider_write_not_started"))
        self.raw.fs_delete_empty.assert_called_once()
        self.raw.fs_delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
