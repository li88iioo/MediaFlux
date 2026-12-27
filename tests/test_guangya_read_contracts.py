"""光鸭真盘响应契约：失败非空、游标翻页、任务终态与写后复核。"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx

from app import sdk as media_sdk
from app.modules import guangya_recycle as recycle
from app.clients.guangya import GuangYaShareError
from app.clients.guangya import (
    DirectoryEntryLimitError,
    DirectorySnapshotChangedError,
    DirectoryTotalChangedError,
    GuangYaClient,
    IncompleteOfflineTaskListError,
    guangya_provider_task_state,
)
from tests.test_agent_guangya_sdk_capabilities import _RecycleClient, _ShareClient


class ReadClient(GuangYaClient):
    def __init__(self, payload):
        self._raw = mock.Mock()
        self._refresh_after_unauthorized = mock.Mock(return_value={})
        for name in ("fs_files", "fs_detail", "fs_recycle_files", "share_user_list", "cloud_task_list", "get_task_status"):
            getattr(self._raw, name).return_value = payload

    @property
    def raw(self) -> mock.Mock:
        return cast(mock.Mock, self._raw)


class GuangYaReadContractTests(unittest.TestCase):
    def test_failed_and_unknown_lists_are_not_empty_success(self):
        for payload in (
            None, {}, "unexpected", {"code": 500, "msg": "private-provider-error"},
            {"code": 0, "error": "private-token", "data": {"list": []}},
            {"data": {"code": 401, "list": []}}, {"data": None},
            {"data": {"total": 5}}, {"data": {"list": [None]}},
        ):
            for method in ("list_dir", "list_recycle", "list_user_shares", "list_offline_tasks"):
                with self.subTest(payload=payload, method=method):
                    with self.assertRaises(RuntimeError) as caught:
                        getattr(ReadClient(payload), method)()
                    self.assertNotIn("private-", str(caught.exception))

    def test_error_details_and_task_responses_are_not_missing_objects(self):
        for payload in (None, {}, {"code": 500}, {"error": "private-error"}):
            for method in ("file_info", "task_status"):
                with self.subTest(method=method, payload=payload), self.assertRaises(RuntimeError):
                    getattr(ReadClient(payload), method)("private-id")

    def test_file_absence_needs_a_successful_empty_detail_response(self):
        for payload in ({"data": {}}, {"data": "invalid"}, {"data": {"fileInfo": {}}}):
            with self.subTest(payload=payload), self.assertRaises(RuntimeError):
                ReadClient(payload).file_info("f")
        self.assertIsNone(ReadClient({"msg": "success", "data": {}}).file_info("f"))
        self.assertIsNone(ReadClient({"code": 0, "data": {"fileInfo": None}}).file_info("f"))

    def test_actual_empty_share_and_nested_list_shapes(self):
        self.assertEqual(GuangYaClient._extract_list({"msg": "success", "data": {}}), [])
        self.assertEqual(GuangYaClient._extract_list({"data": {"total": 0, "list": []}}), [])
        item = {"fileId": "f", "fileName": "sample", "resType": 2}
        for key in ("file_list", "fileList", "files", "list", "res_list"):
            with self.subTest(key=key):
                self.assertEqual(GuangYaClient._extract_list({"data": {key: [item]}}), [item])

    def test_short_pages_with_remaining_total_are_not_truncated(self):
        for method, sdk in (
            ("list_dir", "fs_files"), ("list_recycle", "fs_recycle_files"),
            ("list_user_shares", "share_user_list"), ("list_offline_tasks", "cloud_task_list"),
        ):
            client = ReadClient(None)
            pages: list[dict[str, Any]] = [
                {"data": {"list": [{"fileId": n, "fileName": n, "shareId": n, "taskId": n}]}}
                for n in ("a", "b", "c")
            ]
            pages[0]["data"]["total"] = 3
            getattr(client.raw, sdk).side_effect = pages
            with self.subTest(method=method):
                self.assertEqual(len(getattr(client, method)()), 3)
                self.assertEqual(getattr(client.raw, sdk).call_count, 3)

    def test_offline_task_list_rejects_a_contradictory_total_or_premature_end(self):
        for metadata in ({"total": 2}, {"hasMore": False}):
            with self.subTest(metadata=metadata):
                client = ReadClient(None)
                client.raw.cloud_task_list.side_effect = [
                    {"data": {"total": 3, "list": [{"taskId": "a"}]}},
                    {"data": {**metadata, "list": [{"taskId": "b"}]}},
                ]
                with self.assertRaises(IncompleteOfflineTaskListError):
                    client.list_offline_tasks()

    def test_directory_page_size_tracks_the_read_budget(self):
        for limit, size in ((None, 1000), (0, 2), (1, 2), (17, 18), (999, 1000), (100000, 1000)):
            with self.subTest(limit=limit):
                client = ReadClient({"data": {"total": 0, "list": []}})
                self.assertEqual(list(client.iter_dir(max_items=limit)), [])
                assert client.raw is not None
                self.assertEqual(client.raw.fs_files.call_args.kwargs["page_size"], size)

    def test_root_directory_keeps_zero_parent_for_entries_without_parent_field(self):
        client = ReadClient({"msg": "success", "data": {
            "total": 1, "list": [{"fileId": "root-file", "fileName": "root.mkv"}],
        }})

        entries = client.list_dir()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].parent_id, "0")
        assert client.raw is not None
        self.assertIsNone(client.raw.fs_files.call_args.kwargs["parent_id"])

    def test_large_directory_reads_complete_result_in_two_pages(self):
        rows = [{"fileId": str(i), "fileName": f"{i}.mkv"} for i in range(1201)]
        client = ReadClient(None)
        def files(*, parent_id, page, page_size):
            return {"data": {"total": len(rows), "list": rows[page * page_size:(page + 1) * page_size]}}
        assert client.raw is not None
        client.raw.fs_files.side_effect = files
        self.assertEqual([f.file_id for f in client.list_dir()], [str(i) for i in range(1201)])
        self.assertEqual(client.raw.fs_files.call_count, 2)
        self.assertEqual([c.kwargs["page"] for c in client.raw.fs_files.call_args_list], [0, 1])

    def _directory_over_http(self, respond):
        requests = []

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/userres/v1/file/get_file_list")
            body = json.loads(request.content)
            self.assertEqual(body["parentId"], "")
            page, size = body["page"], body["pageSize"]
            requests.append((page, size))
            return httpx.Response(200, json={"msg": "success", "data": respond(page, size)})

        token = Path(self.enterContext(TemporaryDirectory())) / "token.json"
        token.write_text(json.dumps({"access_token": "fixture", "device_id": "fixture"}), encoding="utf-8")
        client = GuangYaClient(token_file=token)
        self.addCleanup(client.close)
        raw = client.raw
        raw._client.close()
        raw._client = httpx.Client(transport=httpx.MockTransport(handle), trust_env=False)
        return client, requests

    def test_sdk_directory_reads_capped_pages_without_skipping_or_repeating(self):
        for cap, count, cap_before_offset, first_metadata, page_count in (
            (100, 237, True, {}, 3),
            (100, 237, False, {}, 3),
            (100, 237, False, {"hasMore": True}, 3),
            (100, 237, False, {"total": 237}, 3),
            (100, 100, False, {}, 2),
            (100, 200, True, {}, 3),
            (200, 537, False, {}, 3),
            (1000, 1201, True, {}, 2),
            (100, 99, True, {}, 1),
        ):
            with self.subTest(cap=cap, count=count, metadata=first_metadata, cap_before_offset=cap_before_offset):
                rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(count)]

                def respond(page, requested_size):
                    size = min(requested_size, cap)
                    offset = page * (size if cap_before_offset else requested_size)
                    files = rows[offset:offset + size]
                    if page == 0:
                        return {"list": files, **first_metadata}
                    return {"list": files} if files else {}

                client, requests = self._directory_over_http(respond)
                with mock.patch("app.clients.guangya.GuangYaClient", return_value=client):
                    result = media_sdk.cloud.list()

                self.assertEqual(result["total"], count)
                self.assertEqual([item["file_id"] for item in result["items"]], [row["fileId"] for row in rows])
                self.assertTrue(result["scan_complete"])
                self.assertFalse(result["has_more"])
                expected = [(0, 1000)] + [(page, cap) for page in range(1, page_count)]
                if page_count > 1 and count % cap and "total" not in first_metadata:
                    expected.append((count, 1))
                self.assertEqual(requests, expected)

    def test_sdk_directory_does_not_accept_a_truncated_page_without_total(self):
        for count, last_flag in ((200, {}), (237, {}), (200, {"hasMore": False})):
            with self.subTest(count=count, last_flag=last_flag):
                rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(count)]

                def respond(page, requested_size, rows=rows, last_flag=last_flag):
                    size = min(requested_size, 100)
                    items = rows[page * size:(page + 1) * size]
                    return {"list": items[:-1], **last_flag} if page == 1 else {"list": items}

                client, requests = self._directory_over_http(respond)
                with (
                    mock.patch("app.clients.guangya.GuangYaClient", return_value=client),
                    self.assertRaisesRegex(DirectorySnapshotChangedError, "短页"),
                ):
                    media_sdk.cloud.list()
                self.assertEqual(requests, [(0, 1000), (1, 100), (199, 1)])

    def test_directory_rejects_an_offset_gap_as_soon_as_more_entries_are_advertised(self):
        for metadata in ({"total": 237}, {"hasMore": True}):
            with self.subTest(metadata=metadata):
                rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(237)]

                def respond(page, size, rows=rows, metadata=metadata):
                    items = rows[page * size:page * size + 100]
                    return {"list": items[:-1] if page == 1 else items, **(metadata if page < 2 else {})}

                client, requests = self._directory_over_http(respond)
                with self.assertRaisesRegex(DirectorySnapshotChangedError, "短页"):
                    client.list_dir()
                self.assertEqual(requests, [(0, 1000), (1, 100)])

    def test_sdk_directory_rejects_a_repeated_unmarked_page(self):
        rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(100)]

        def repeat_page(page, size):
            self.assertLess(page, 2)
            return {"list": rows}

        client, requests = self._directory_over_http(repeat_page)

        with mock.patch("app.clients.guangya.GuangYaClient", return_value=client):
            with self.assertRaisesRegex(DirectorySnapshotChangedError, "分页未推进"):
                media_sdk.cloud.list()

        self.assertEqual([page for page, _ in requests], [0, 1])

    def test_sdk_directory_cancellation_stops_before_fetching_another_page(self):
        stopped = threading.Event()
        rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(100)]

        def respond(page, size):
            stopped.set()
            return {"list": rows}

        client, requests = self._directory_over_http(respond)
        with mock.patch("app.clients.guangya.GuangYaClient", return_value=client), media_sdk.call_owner(
            "directory-reader", cancelled=stopped.is_set,
        ):
            with self.assertRaisesRegex(InterruptedError, "目录读取已停止"):
                media_sdk.cloud.list()

        self.assertEqual([page for page, _ in requests], [0])

    def test_directory_explicit_end_skips_the_extra_request_on_a_full_page(self):
        rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(100)]
        for end in ({"total": len(rows)}, {"hasMore": False}):
            with self.subTest(end=end):
                client, requests = self._directory_over_http(lambda page, size: {"list": rows, **end})
                self.assertEqual([item.file_id for item in client.list_dir()], [row["fileId"] for row in rows])
                self.assertEqual([page for page, _ in requests], [0])

    def test_directory_item_budget_detects_overflow_on_the_unmarked_next_page(self):
        rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(101)]

        def respond(page, size):
            start = page * size
            return {"list": rows[start:start + min(size, 100)]}

        client, requests = self._directory_over_http(respond)
        with self.assertRaisesRegex(DirectoryEntryLimitError, "安全上限 100"):
            list(client.iter_dir(max_items=100))

        self.assertEqual(requests, [(0, 101), (1, 100)])

    def test_small_budget_requests_only_one_extra_item_for_overflow_detection(self):
        rows = [{"fileId": str(i), "fileName": f"{i}.mkv"} for i in range(50)]
        client = ReadClient(None)
        def files(*, parent_id, page, page_size):
            return {"data": {"total": len(rows), "list": rows[page * page_size:(page + 1) * page_size]}}
        assert client.raw is not None
        client.raw.fs_files.side_effect = files
        with self.assertRaises(DirectoryEntryLimitError):
            list(client.iter_dir(max_items=2))
        assert client.raw is not None
        self.assertEqual(client.raw.fs_files.call_count, 1)
        self.assertEqual(client.raw.fs_files.call_args.kwargs["page_size"], 3)

    def test_directory_pagination_accepts_stable_total_across_pages(self):
        for first_count in (1, 99):
            with self.subTest(first_count=first_count):
                rows = [{"fileId": f"f{i}", "fileName": f"{i}.mkv"} for i in range(first_count + 1)]
                client = ReadClient(None)
                assert client.raw is not None
                client.raw.fs_files.side_effect = [
                    {"data": {"total": len(rows), "list": rows[:first_count]}},
                    {"data": {"total": len(rows), "list": rows[first_count:], "hasMore": False}},
                ]

                self.assertEqual([item.file_id for item in client.list_dir()], [row["fileId"] for row in rows])
                self.assertEqual([call.kwargs["page_size"] for call in client.raw.fs_files.call_args_list], [1000, 1000])

    def test_directory_pagination_rejects_changed_total(self):
        cases = (
            (
                {"total": 2, "list": [{"fileId": "a", "fileName": "A"}]},
                {"total": 3, "list": [{"fileId": "b", "fileName": "B"}]},
            ),
            (
                {"total": 3, "list": [{"fileId": "a", "fileName": "A"}, {"fileId": "b", "fileName": "B"}]},
                {"total": 2, "list": []},
            ),
        )
        for first, second in cases:
            client = ReadClient(None)
            assert client.raw is not None
            client.raw.fs_files.side_effect = [
                {"data": first}, {"data": second},
            ]
            with self.subTest(first_total=first["total"], second_total=second["total"]):
                with self.assertRaisesRegex(RuntimeError, "分页总数发生变化") as caught:
                    client.list_dir()
                self.assertNotIn("private", str(caught.exception))
                assert client.raw is not None
                self.assertEqual(client.raw.fs_files.call_count, 2)

    def test_directory_iterator_can_stop_before_unrelated_malformed_item(self):
        client = ReadClient({"data": {"total": 2, "list": [
            {"fileId": "wanted", "fileName": "Wanted.mkv", "size": 1},
            {"fileId": "other", "fileName": "Other.mkv", "size": "invalid"},
        ]}})
        items = client.iter_dir("source")
        self.assertEqual(next(items).file_id, "wanted")
        # 精准定位找到目标可立即结束；完整枚举仍必须暴露坏条目。
        with self.assertRaises(ValueError):
            next(items)
        assert client.raw is not None
        self.assertEqual(client.raw.fs_files.call_count, 1)

    def test_directory_snapshot_budget_refusal_uses_one_authoritative_page(self):
        rows = [
            {"fileId": str(index), "fileName": f"{index}.mkv", "parentId": "0"}
            for index in range(1000)
        ]
        client = ReadClient(None)
        assert client.raw is not None
        client.raw.fs_files.return_value = {"msg": "success", "data": {
            "total": 1001, "list": rows, "hasMore": True,
        }}

        self.assertIsNone(client.read_directory_snapshot(request_budget=3, max_items=2000))
        client.raw.fs_files.assert_called_once_with(parent_id="*", page=0, page_size=1000)

    def test_directory_snapshot_requires_two_equal_rounds_and_independent_roots(self):
        rows = [
            {"fileId": "a", "fileName": "A", "parentId": 0, "size": 10, "etag": "v1"},
            {"fileId": "b", "fileName": "B", "size": 20},
        ]
        client = ReadClient({"data": {"total": 2, "list": rows}})
        snapshot = client.read_directory_snapshot(request_budget=3, max_items=2)
        assert snapshot is not None
        self.assertEqual(set(snapshot), {"a", "b"})
        self.assertTrue(all(file.parent_id == "0" for file in snapshot.values()))
        self.assertEqual([c.kwargs["parent_id"] for c in client.raw.fs_files.call_args_list], ["*", "*", None])

    def test_snapshot_root_pages_cannot_exceed_remaining_request_budget(self):
        rows = [{"fileId": str(i), "fileName": str(i), "parentId": "0"} for i in range(1001)]
        client = ReadClient(None)
        def files(*, parent_id, page, page_size):
            return {"data": {"total": len(rows), "list": rows[page * page_size:(page + 1) * page_size]}}
        assert client.raw is not None
        client.raw.fs_files.side_effect = files
        with self.assertRaisesRegex(RuntimeError, "超过请求预算"):
            client.read_directory_snapshot(request_budget=5, max_items=2000)
        assert client.raw is not None
        self.assertEqual(client.raw.fs_files.call_count, 5)
        client.raw.fs_files.reset_mock()
        snapshot = client.read_directory_snapshot(request_budget=6, max_items=2000)
        assert snapshot is not None
        self.assertEqual(len(snapshot), 1001)
        self.assertEqual(client.raw.fs_files.call_count, 6)

    def test_root_check_proves_membership_without_replaying_the_account(self):
        directory = {"fileId": "d", "fileName": "Shows", "resType": 2}
        video = {"fileId": "f", "fileName": "Movie.mkv", "size": 12, "gcid": "v1", "parentId": "0"}
        account = {"data": {"list": [directory, video], "total": 2}}
        for change, ok in (
            ({}, True), ({"utime": 25}, False),
            ({"fileId": "other"}, False), ({"fileName": "Other.mkv"}, False),
            ({"size": 13}, False), ({"gcid": "v2"}, False), ({"resType": 2}, False),
            ({"parentId": "elsewhere"}, False), ({"parentId": "0", "parentID": "elsewhere"}, False),
        ):
            with self.subTest(change=change):
                client = ReadClient(None)
                root = {"data": {"list": [{**video, **change}, directory], "total": 2}}
                client.raw.fs_files.side_effect = lambda **kw: root if kw["parent_id"] is None else account
                if ok:
                    snapshot = client.read_directory_snapshot(request_budget=20, max_items=2)
                    self.assertEqual(set(snapshot or {}), {"d", "f"})
                else:
                    with self.assertRaisesRegex(RuntimeError, "根目录|归属"):
                        client.read_directory_snapshot(request_budget=20, max_items=2)
                self.assertEqual([call.kwargs["parent_id"] for call in client.raw.fs_files.call_args_list],
                                 ["*", "*", None])

    def test_directory_snapshot_missing_parent_must_be_proven_by_root_listing(self):
        client = ReadClient(None)
        first = {"data": {"total": 1, "list": [{"fileId": "a", "fileName": "A"}]}}
        assert client.raw is not None
        client.raw.fs_files.side_effect = [first, first, {"data": {"total": 0, "list": []}}]
        with self.assertRaisesRegex(RuntimeError, "根目录列表不一致"):
            client.read_directory_snapshot(request_budget=3, max_items=2)
        assert client.raw is not None
        self.assertEqual(client.raw.fs_files.call_count, 3)

    def test_directory_snapshot_rejects_same_total_replacement_and_field_change(self):
        original = [
            {"fileId": "a", "fileName": "A", "parentId": "0", "size": 10},
            {"fileId": "b", "fileName": "B", "parentId": "0", "size": 20},
        ]
        replacements = (
            [
                {"fileId": "a", "fileName": "A", "parentId": "0", "size": 11},
                {"fileId": "b", "fileName": "B", "parentId": "0", "size": 20},
            ],
            [
                {"fileId": "a", "fileName": "A", "parentId": "0", "size": 10},
                {"fileId": "c", "fileName": "C", "parentId": "0", "size": 20},
            ],
        )
        for replacement in replacements:
            client = ReadClient(None)
            assert client.raw is not None
            client.raw.fs_files.side_effect = [
                {"msg": "success", "data": {"total": 2, "list": deepcopy(original)}},
                {"msg": "success", "data": {"total": 2, "list": deepcopy(replacement)}},
            ]
            with self.subTest(replacement=replacement), self.assertRaisesRegex(RuntimeError, "两轮快照不一致"):
                client.read_directory_snapshot(request_budget=3, max_items=2)
            assert client.raw is not None
            self.assertEqual(client.raw.fs_files.call_count, 2)

    def test_directory_snapshot_cancellation_is_an_error_not_a_partial_snapshot(self):
        before_request = ReadClient(None)
        with self.assertRaisesRegex(RuntimeError, "已取消"):
            before_request.read_directory_snapshot(request_budget=2, max_items=10, should_stop=lambda: True)
        assert before_request.raw is not None
        before_request.raw.fs_files.assert_not_called()

        after_first_request = ReadClient(None)
        assert after_first_request.raw is not None
        after_first_request.raw.fs_files.return_value = {"msg": "success", "data": {
            "total": 1, "list": [{"fileId": "a", "fileName": "A", "parentId": "0"}],
        }}
        with self.assertRaisesRegex(RuntimeError, "已取消"):
            after_first_request.read_directory_snapshot(
                request_budget=2,
                max_items=10,
                should_stop=lambda: after_first_request.raw.fs_files.call_count > 0,
            )
        assert after_first_request.raw is not None
        after_first_request.raw.fs_files.assert_called_once()

    def test_directory_snapshot_rejects_invalid_identity_parent_and_total_contracts(self):
        cases = (
            ("duplicate id", {"total": 2, "list": [
                {"fileId": "a", "parentId": "0"}, {"fileId": "a", "parentId": "0"},
            ]}, "重复file_id"),
            ("missing id", {"total": 1, "list": [{"fileName": "A", "parentId": "0"}]}, "缺少file_id"),
            ("missing total", {"list": []}, "缺少有效total"),
        )
        for label, data, message in cases:
            client = ReadClient(None)
            assert client.raw is not None
            client.raw.fs_files.return_value = {"msg": "success", "data": data}
            with self.subTest(label=label), self.assertRaisesRegex(RuntimeError, message):
                client.read_directory_snapshot(request_budget=10, max_items=10)
            assert client.raw is not None
            self.assertEqual(client.raw.fs_files.call_count, 3 if label == "duplicate id" else 1)

    def test_directory_snapshot_rejects_changed_total_and_server_page_shrink(self):
        rows = [
            {"fileId": str(index), "fileName": str(index), "parentId": "0"}
            for index in range(1000)
        ]
        changed_total = ReadClient(None)
        assert changed_total.raw is not None
        changed_total.raw.fs_files.side_effect = [
            {"msg": "success", "data": {"total": 1001, "list": rows, "hasMore": True}},
            {"msg": "success", "data": {"total": 1002, "list": [{
                "fileId": "1000", "fileName": "1000", "parentId": "0",
            }], "hasMore": True}},
        ]
        with self.assertRaisesRegex(DirectoryTotalChangedError, "分页总数发生变化.*第 2 页.*1001.*1002") as caught:
            changed_total.read_directory_snapshot(request_budget=5, max_items=2000)
        self.assertTrue(caught.exception.account_wide)
        assert changed_total.raw is not None
        self.assertEqual(changed_total.raw.fs_files.call_count, 2)

        root_check = ReadClient(None)
        small = {"data": {"total": 1, "list": rows[:1]}}
        root_check.raw.fs_files.side_effect = [
            small, small, {"data": {"total": 1001, "list": rows}}, {"data": {"total": 1002, "list": []}},
        ]
        with self.assertRaises(DirectoryTotalChangedError) as root_error:
            root_check.read_directory_snapshot(request_budget=4, max_items=2000)
        self.assertFalse(root_error.exception.account_wide)

        shrunk = ReadClient(None)
        assert shrunk.raw is not None
        shrunk.raw.fs_files.return_value = {"msg": "success", "data": {
            "total": 1001, "list": rows[:500], "hasMore": True,
        }}
        with self.assertRaisesRegex(RuntimeError, "服务端缩页"):
            shrunk.read_directory_snapshot(request_budget=5, max_items=2000)
        # 缩页按协议错误处理，不降级成成本拒绝或继续超预算翻页。
        assert shrunk.raw is not None
        shrunk.raw.fs_files.assert_called_once()

    def test_empty_directory_acknowledgement_needs_matching_first_read(self):
        empty = {"msg": "success", "data": {}}
        client = ReadClient(empty)
        self.assertEqual(list(client.iter_dir("p")), [])
        self.assertEqual(client.recheck_directory("p", 0), [])
        for expected_count, payload in (
            (1, empty), (0, {"data": {}}), (0, {"msg": "success", "data": {"total": None}}),
            (0, {"msg": "success", "data": {"hasMore": True}}),
            (0, {**empty, "total": 1}), (0, {**empty, "hasMore": True}),
            (0, {"code": 403, "data": {}}), (0, {"msg": "success", "data": {"list": [{"fileId": "a"}]}}),
        ):
            with self.subTest(payload=payload, expected=expected_count), self.assertRaises(RuntimeError):
                ReadClient(payload).recheck_directory("p", expected_count)
        with self.assertRaisesRegex(RuntimeError, "有效total"):
            client.read_directory_snapshot(request_budget=3, max_items=10)

    def test_source_recheck_requires_complete_unique_membership_and_consistent_paging(self):
        a = {"fileId": "a", "parentId": "p"}
        b = {"fileId": "b"}
        first = {"data": {"total": 2, "list": [a], "hasMore": True}}
        client = ReadClient(None)
        client.raw.fs_files.side_effect = [first, {"data": {"list": [b]}}]
        self.assertEqual([item.file_id for item in client.recheck_directory("p", 2)], ["a", "b"])
        for last, message in (
            ({"total": 2, "list": [a]}, "重复"),
            ({"total": 2, "list": [{**b, "parentId": "other"}]}, "归属"),
            ({"total": 2, "list": [{**b, "parentId": 0}]}, "归属"),
            ({"total": 2, "list": [{**b, "parentId": "p", "parentID": "other"}]}, "归属"),
            ({"total": 3, "list": [b]}, "分页总数发生变化"),
            ({"total": None, "list": [b]}, "有效total"),
            ({"total": 2, "list": [b], "hasMore": True}, "分页标记"),
            ({"total": 2, "list": [b, {"fileId": "c"}]}, "超过总数"),
        ):
            with self.subTest(last=last, message=message):
                client.raw.fs_files.side_effect = [first, {"data": last}]
                with self.assertRaisesRegex(RuntimeError, message) as caught:
                    client.recheck_directory("p", 2)
                if isinstance(caught.exception, DirectoryTotalChangedError):
                    self.assertFalse(caught.exception.account_wide)

    def test_unstable_snapshot_is_discarded_not_deduped_and_stable_rounds_are_required(self):
        a = {"fileId": "a", "fileName": "A", "parentId": "0"}
        b = {"fileId": "b", "fileName": "B", "parentId": "0"}
        bad = {"data": {"total": 2, "list": [a, a]}}
        good = {"data": {"total": 2, "list": [a, b]}}
        client = ReadClient(None)
        assert client.raw is not None
        client.raw.fs_files.side_effect = [bad, good, good, good]
        result = client.read_directory_snapshot(request_budget=4, max_items=2)
        assert result is not None
        self.assertEqual(set(result), {"a", "b"})
        self.assertEqual(client.raw.fs_files.call_count, 4)
        self.assertEqual([c.kwargs["parent_id"] for c in client.raw.fs_files.call_args_list], ["*", "*", "*", None])

    def test_snapshot_retry_never_exceeds_original_budget_or_returns_partial_data(self):
        a = {"fileId": "a", "fileName": "A", "parentId": "0"}
        client = ReadClient(None)
        assert client.raw is not None
        client.raw.fs_files.return_value = {"data": {"total": 2, "list": [a, a]}}
        with self.assertRaisesRegex(RuntimeError, "重复file_id"):
            client.read_directory_snapshot(request_budget=2, max_items=2)
        assert client.raw is not None
        self.assertEqual(client.raw.fs_files.call_count, 1)

    def test_inflight_pages_are_charged_and_drained_on_drift_or_stop(self):
        # 首页缩到一条，之后五页一轮。12 次只够协商、双轮和根核验各一次。
        for abort in ("changed", "cancel"):
            with self.subTest(abort=abort), ThreadPoolExecutor(max_workers=4) as pool:
                stop = threading.Event()
                together = threading.Barrier(4)
                completed = []
                client = ReadClient(None)

                def page_response(*, parent_id, page, page_size):
                    if page:
                        together.wait(timeout=2)
                        if abort == "cancel":
                            stop.set()
                    completed.append(page)
                    total = 6 if abort == "changed" and page == 1 else 5
                    return {"data": {"total": total, "list": [{"fileId": f"item-{page}"}]}}

                client.raw.fs_files.side_effect = page_response
                message = "分页总数发生变化" if abort == "changed" else "取消"
                with self.assertRaisesRegex(RuntimeError, message):
                    client.read_directory_snapshot(
                        request_budget=12, max_items=10, page_executor=pool, should_stop=stop.is_set,
                    )
                self.assertEqual(sorted(completed), [0, 0, 1, 2, 3, 4])
                self.assertEqual(client.raw.fs_files.call_count, 6)

    def test_directory_terminal_page_without_total_checks_locked_count(self):
        enough = ReadClient(None)
        assert enough.raw is not None
        enough.raw.fs_files.side_effect = [
            {"data": {"total": 2, "list": [
                {"fileId": "a", "fileName": "A"}, {"fileId": "b", "fileName": "B"},
            ], "hasMore": True}},
            {"data": {"list": [], "hasMore": False}},
        ]
        self.assertEqual([item.file_id for item in enough.list_dir()], ["a", "b"])

        short = ReadClient(None)
        assert short.raw is not None
        short.raw.fs_files.side_effect = [
            {"data": {"total": 3, "list": [
                {"fileId": "a", "fileName": "A"}, {"fileId": "b", "fileName": "B"},
            ], "hasMore": True}},
            {"data": {"list": [], "hasMore": False}},
        ]
        with self.assertRaisesRegex(RuntimeError, "条目数与总数不一致"):
            short.list_dir()
        assert short.raw is not None
        self.assertEqual(short.raw.fs_files.call_count, 2)

    def test_directory_duplicate_ids_do_not_block_page_progress(self):
        client = ReadClient(None)
        assert client.raw is not None
        client.raw.fs_files.side_effect = [
            {"data": {"total": 2, "list": [{"fileId": "a", "fileName": "A"}]}},
            {"data": {"total": 2, "list": [
                {"fileId": "a", "fileName": "A"}, {"fileId": "b", "fileName": "B"},
            ], "hasMore": False}},
        ]

        self.assertEqual([item.file_id for item in client.list_dir()], ["a", "b"])
        self.assertEqual(client.raw.fs_files.call_count, 2)

    def test_directory_total_ignores_bool_until_valid_total_appears(self):
        client = ReadClient(None)
        assert client.raw is not None
        client.raw.fs_files.side_effect = [
            {"data": {"total": True, "list": [{"fileId": "a", "fileName": "A"}], "hasMore": True}},
            {"data": {"total": 2, "list": [{"fileId": "b", "fileName": "B"}], "hasMore": False}},
        ]

        self.assertEqual([item.file_id for item in client.list_dir()], ["a", "b"])

    def test_directory_cancellation_and_item_budget_keep_existing_behavior(self):
        cancelled = ReadClient(None)
        assert cancelled.raw is not None
        cancelled.raw.fs_files.return_value = {"data": {
            "total": 2, "list": [{"fileId": "a", "fileName": "A"}],
        }}
        rows = list(cancelled.iter_dir(should_stop=lambda: cancelled.raw.fs_files.call_count > 0))
        self.assertEqual([item.file_id for item in rows], ["a"])
        cancelled.raw.fs_files.assert_called_once()

        limited = ReadClient(None)
        assert limited.raw is not None
        limited.raw.fs_files.side_effect = [
            {"data": {"total": 3, "list": [
                {"fileId": "a", "fileName": "A"}, {"fileId": "b", "fileName": "B"},
            ]}},
            {"data": {"total": 3, "list": [{"fileId": "c", "fileName": "C"}]}},
        ]
        with self.assertRaises(DirectoryEntryLimitError):
            list(limited.iter_dir(max_items=2))
        assert limited.raw is not None
        self.assertEqual(limited.raw.fs_files.call_count, 2)

    def test_error_on_second_page_does_not_return_first_page_as_complete(self):
        for method, sdk in (("list_dir", "fs_files"), ("list_recycle", "fs_recycle_files"), ("list_user_shares", "share_user_list")):
            client = ReadClient(None)
            getattr(client.raw, sdk).side_effect = [
                {"data": {"total": 2, "list": [{"fileId": "1", "fileName": "a", "shareId": "s"}]}},
                {"code": 500},
            ]
            with self.subTest(method=method), self.assertRaises(RuntimeError):
                getattr(client, method)()

    def test_offline_cursor_protocol_instead_of_ignored_page_number(self):
        client = ReadClient({"msg": "success", "data": {
            "total": 2, "list": [{"taskId": "a", "fileName": "A", "status": 2}],
            "cursor": "private-cursor", "hasMore": True,
        }})
        assert client.raw is not None
        client.raw.request.return_value = httpx.Response(200, json={"msg": "success", "data": {
            "total": 2, "list": [{"taskId": "b", "fileName": "B", "status": 2}],
            "cursor": "next-cursor", "hasMore": False,
        }})
        result = client.list_offline_tasks()
        self.assertEqual([x["id"] for x in result], ["a", "b"])
        client.raw.cloud_task_list.assert_called_once()
        request = client.raw.request.call_args
        self.assertEqual(request.kwargs["json"]["cursor"], "private-cursor")
        self.assertNotIn("page", request.kwargs["json"])

    def test_offline_cursor_end_omits_list_but_retains_total(self):
        client = ReadClient({"msg": "success", "data": {
            "total": 1, "list": [{"taskId": "a", "fileName": "A", "status": 2}],
            "cursor": "cursor", "hasMore": True,
        }})
        assert client.raw is not None
        client.raw.request.return_value = httpx.Response(200, json={"msg": "success", "data": {
            "total": 1, "cursor": "cursor", "statusCounts": [],
        }})
        self.assertEqual(len(client.list_offline_tasks()), 1)
        client.raw.request.assert_called_once()
        assert client.raw is not None
        client.raw.request.return_value = httpx.Response(200, json={"msg": "success", "data": {
            "total": 2, "cursor": "cursor", "statusCounts": [],
        }})
        with self.assertRaises(IncompleteOfflineTaskListError):
            client.list_offline_tasks()

    def test_offline_stuck_cursor_and_repeated_short_page_fail_closed(self):
        first = {"msg": "success", "data": {
            "total": 3, "hasMore": True, "cursor": "cursor",
            "list": [{"taskId": "a", "fileName": "A", "status": 2}],
        }}
        for second_id in ("a", "b"):
            client = ReadClient(first)
            second = deepcopy(first)
            second["data"]["list"][0]["taskId"] = second_id
            assert client.raw is not None
            client.raw.request.return_value = httpx.Response(200, json=second)
            with self.subTest(second_id=second_id), self.assertRaises(IncompleteOfflineTaskListError):
                client.list_offline_tasks()

    def test_shared_file_cursor_and_budget_are_explicit(self):
        raw = mock.Mock()
        raw.share_access_token.return_value = {"data": {"accessToken": "private-token"}}
        raw.share_files_list.return_value = {"msg": "success", "data": {
            "list": [{"fileId": "f1", "fileName": "one"}], "total": 2, "cursor": "next",
        }}
        raw._public_post.return_value = {"msg": "success", "data": {
            "list": [{"fileId": "f2", "fileName": "two"}], "total": 2, "cursor": "end",
        }}
        with mock.patch("app.clients.guangya._load_raw", return_value=raw):
            result = ReadClient(None).list_share_files("https://www.guangyapan.com/s/public_test", page_size=10)
            self.assertEqual(result["count"], 2)
            self.assertNotIn("private-token", json.dumps(result))
            self.assertEqual(raw._public_post.call_args.args[1]["cursor"], "next")
            with self.assertRaisesRegex(RuntimeError, "分页上限"):
                ReadClient(None).list_share_files("https://www.guangyapan.com/s/public_test", page_size=10, max_pages=1)

    def test_full_share_list_rejects_legacy_full_page_at_budget(self):
        raw = mock.Mock()
        raw.share_access_token.return_value = {"data": {"accessToken": "private-token"}}
        raw.share_files_list.return_value = {"data": {"list": [
            {"fileId": "f1", "fileName": "one"},
            {"fileId": "f2", "fileName": "two"},
        ]}}
        with mock.patch("app.clients.guangya._load_raw", return_value=raw), self.assertRaisesRegex(
            RuntimeError, "分页上限",
        ):
            ReadClient(None).list_share_files(
                "https://www.guangyapan.com/s/public_test", page_size=2, max_pages=1,
            )
        raw.share_files_list.assert_called_once()
        raw._public_post.assert_not_called()

    def test_share_inspection_reads_all_pages_with_one_token(self):
        raw = mock.Mock()
        raw.share_access_token.return_value = {"data": {"accessToken": "private-token"}}
        raw.share_files_list.return_value = {"msg": "success", "data": {
            "list": [{"fileId": f"f{i}", "fileName": str(i)} for i in range(200)],
            "total": 202, "cursor": "next",
        }}
        raw._public_post.side_effect = [
            {"data": {"list": [{"fileId": "f200", "fileName": "middle"}], "cursor": "last"}},
            {"data": {"list": [{"fileId": "f201", "fileName": "last"}]}},
        ]
        with mock.patch("app.clients.guangya._load_raw", return_value=raw):
            result = ReadClient(None).inspect_share("https://www.guangyapan.com/s/public_test")
            self.assertEqual(result["count"], 202)
            self.assertEqual(result["files"][-1]["id"], "f201")
            self.assertEqual(result["access_token"], "private-token")
            self.assertFalse(result["has_more"])
            raw.share_access_token.assert_called_once()
            self.assertEqual([call.args[1]["cursor"] for call in raw._public_post.call_args_list], ["next", "last"])
            with self.assertRaisesRegex(RuntimeError, "分页上限"):
                ReadClient(None).inspect_share("https://www.guangyapan.com/s/public_test", max_pages=1)

    def test_share_preview_marks_a_successful_short_page_as_final(self):
        raw = mock.Mock()
        raw.share_access_token.return_value = {"data": {"accessToken": "private-token"}}
        raw.share_files_list.return_value = {"msg": "success", "data": {"list": [
            {"fileId": "f1", "fileName": "one"},
        ]}}
        with mock.patch("app.clients.guangya._load_raw", return_value=raw):
            result = ReadClient(None).inspect_share("https://www.guangyapan.com/s/public_test")
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["has_more"])
        raw.share_files_list.assert_called_once()
        raw._public_post.assert_not_called()

    def test_share_preview_does_not_hide_provider_or_item_errors(self):
        for response in ({"code": 500, "msg": "private-error"}, {"data": {"list": [None]}}):
            raw = mock.Mock()
            raw.share_access_token.return_value = {"data": {"accessToken": "private-token"}}
            raw.share_files_list.return_value = response
            with self.subTest(response=response), mock.patch(
                "app.clients.guangya._load_raw", return_value=raw,
            ), self.assertRaises(RuntimeError):
                ReadClient(None).inspect_share("https://www.guangyapan.com/s/public_test")
            raw._public_post.assert_not_called()


class GuangYaAgentReadCompletionTests(unittest.TestCase):
    def test_generic_provider_task_state_does_not_use_offline_task_codes(self):
        for payload, expected in (
            ({"status": 0}, "running"),
            ({"status": 1}, "running"),
            ({"status": 2, "detail": {"code": 0}}, "completed"),
            ({"status": 2, "detail": {"code": 157}}, "failed"),
            ({"status": 3}, "failed"),
            ({"status": "pending"}, "running"),
            ({"status": "unknown"}, "unknown"),
            ({"status": 4}, "unknown"),
            ({"status": 5}, "unknown"),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(guangya_provider_task_state({"data": payload}), expected)

    def test_unknown_task_and_terminal_error_detail_are_not_success(self):
        client = _RecycleClient()
        for payload, expected, ok in (
            ({"status": "unknown"}, "unknown", False), ({}, "unknown", False),
            ({"status": 0}, "running", True), ({"status": 1}, "running", True),
            ({"status": 2, "detail": {"code": 0}}, "completed", True),
            ({"status": 2, "detail": {"code": 157, "msg": "private-error"}}, "failed", False),
            ({"status": 3}, "failed", False),
            ({"status": 4}, "unknown", False),
            ({"status": 5}, "unknown", False),
            ({"status": 99}, "unknown", False),
        ):
            with (
                self.subTest(payload=payload),
                mock.patch.object(client, "task_status", return_value={"data": payload}),
            ):
                result = recycle.read_task(cast(GuangYaClient, client), "task")
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["status"] in {"running", "completed"}, ok)
                self.assertNotIn("private-error", json.dumps(result))
                if expected == "completed":
                    self.assertEqual(result["progress"], 1.0)

    def test_restore_and_clear_acceptance_survives_failed_verification(self):
        for operation in ("restore", "clear"):
            client = cast(GuangYaClient, _RecycleClient())
            original = client.list_recycle
            def read_after_write(*, original=original, **kwargs):
                rows = original(**kwargs)
                if not rows:
                    raise RuntimeError("provider-private-error")
                return rows
            snapshot = recycle.prepare_restore(client, ["trash-1"]) if operation == "restore" else recycle.prepare_clear(client)
            execute = recycle.restore_prepared if operation == "restore" else recycle.clear_prepared
            with mock.patch.object(client, "list_recycle", side_effect=read_after_write):
                result = execute(client, snapshot)
            self.assertEqual(result["status"], "accepted")
            self.assertTrue(result["verification_pending"])
            self.assertFalse(result["verified"])
            self.assertEqual(result["task_id"], operation + "-task")
            self.assertNotIn("provider-private-error", json.dumps(result))

    def test_revoke_acceptance_survives_failed_verification(self):
        client = _ShareClient()
        original = client.list_user_shares

        def read_after_write(**kwargs):
            if not client.shares:
                raise RuntimeError("private-error")
            return original(**kwargs)

        snapshot = client.prepare_user_share_revoke(["10001"])
        with mock.patch.object(client, "list_user_shares", side_effect=read_after_write):
            result = client.submit_prepared_user_share(snapshot, revoke=True)
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(result["verification_pending"])
        self.assertFalse(result["verified"])

    def test_share_without_identity_is_not_silently_dropped(self):
        client = _ShareClient()
        client.shares = [{"title": "nameless-id"}]
        with self.assertRaises(GuangYaShareError):
            client.user_share_snapshot()




if __name__ == "__main__":
    unittest.main()
