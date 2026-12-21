"""qB 磁力选集在离线 HTTP 夹具和 SQLite 上的提交、恢复与隔离契约。"""

from __future__ import annotations

import asyncio
import copy
import json
import socket
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit

import pytest
import requests

from app import database as db
from app.clients import qbittorrent as qb
from app.clients.guangya import GuangYaClient
from app.indexers import downloads
from app.modules import download_dispatcher as dispatcher
from app.modules import offline, organize_sources
from app.modules.download_tracker import DownloadTracker, _QBTaskIndex
from app.modules.local_media_models import qb_torrent_identity
from app.repositories import download_requests as repo
from tests.support import assert_present, isolated_test_database
from tests.test_guangya_offline_selection import (
    RESOLVE_SUBFILES_FIXTURE,
    FakeSelectionClient,
)

HASH = "ab" * 20
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Fixture&tr=https%3A%2F%2Ftracker.invalid%2Ffixture"
VIDEO = "Demo.Release.2026.2160p.mkv"
VIDEO_SIZE = 1610612736
SELECTION = qb.QBFileSelection(files=((VIDEO, VIDEO_SIZE),))


class QBServer:
    def __init__(self):
        self.version = "2.15.1"
        self.infohash = HASH
        self.v2_hash = ""
        self.merge_trackers = False
        self.metadata_pending = False
        self.task: dict | None = None
        self.mutations: list[str] = []
        self.got_metadata = False
        self.racing_task = False
        self.unstopped_task = False
        self.premature_payload = 0
        self.ignore_priorities = False
        self.lose_start_reply = False
        self.after_prioritize = Mock()
        # 光鸭的选中文件是索引 0。qB 的实际索引为 2，HTTP 文件列表又与索引乱序。
        self.files = [
            {"index": 1, "size": 104857600, "name": "Release/sample.mp4"},
            {"index": 2, "size": VIDEO_SIZE, "name": f"Release/Season 1/{VIDEO}"},
            {"index": 0, "size": 4096, "name": "Release/readme.txt"},
            {"index": 3, "size": 125829120, "name": "Release/trailer.mp4"},
        ]

    @staticmethod
    def response(payload, status=200):
        response = requests.Response()
        response.status_code = status
        response.encoding = "utf-8"
        response._content = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
        return response

    def request(self, method, url, **kwargs):
        assert url.startswith("http://qb.invalid/api/v2/")
        endpoint = urlsplit(url).path.removeprefix("/api/v2/")
        if method == "GET":
            if endpoint == "app/webapiVersion":
                return self.response(self.version)
            if endpoint == "app/preferences":
                return self.response({"merge_trackers": self.merge_trackers})
            if endpoint == "torrents/info":
                hashes = kwargs["params"]["hashes"].split("|")
                return self.response([self.task] if self.task and self.task["hash"] in hashes else [])
            pytest.fail(f"unexpected GET {endpoint}")

        data = kwargs["data"]
        if endpoint == "torrents/fetchMetadata":
            assert unquote(data["source"]).startswith("magnet:?xt=")
            self.got_metadata = True
            if self.metadata_pending:
                return self.response({}, 202)
            return self.response({
                "hash": self.infohash, "infohash_v1": "" if self.v2_hash else self.infohash,
                "infohash_v2": self.v2_hash,
                "info": {"files": [{"path": item["name"], "length": item["size"]} for item in self.files]},
            })
        if endpoint == "torrents/add":
            assert self.got_metadata
            assert data["stopped"] == "true"
            assert data["stopCondition"] == "MetadataReceived"
            assert data["filePriorities"].split(",") == ["0"] * len(self.files)
            self.mutations.append("add")
            self.task = {
                "hash": self.infohash, "tags": "other-client" if self.racing_task else data["tags"],
                "state": "downloading" if self.unstopped_task else "stoppedUP",
                "downloaded": self.premature_payload,
                "files": [{**item, "priority": 0} for item in self.files],
            }
            return self.response({"success_count": 1, "added_torrent_ids": [self.infohash]})

        assert self.task is not None and self.task["tags"].startswith("mediaflux-selection-")
        if endpoint == "torrents/filePrio":
            self.mutations.append("prioritize")
            assert self.task["state"].startswith("stopped")
            assert data == {"hash": self.infohash, "id": "2", "priority": 1}
            if not self.ignore_priorities:
                for item in self.task["files"]:
                    item["priority"] = int(item["index"] == 2)
            self.after_prioritize()
            return self.response("", 204)
        if endpoint == "torrents/start":
            self.mutations.append("start")
            assert data == {"hashes": self.infohash}
            assert self.task["state"].startswith("stopped")
            assert {item["index"]: item["priority"] for item in self.task["files"]} == {2: 1, 1: 0, 0: 0, 3: 0}
            self.task["state"] = "downloading"
            if self.lose_start_reply:
                raise requests.ReadTimeout()
            return self.response("", 204)
        if endpoint == "torrents/delete":
            self.mutations.append("delete")
            assert data == {"hashes": self.infohash, "deleteFiles": "false"}
            self.task = None
            return self.response("", 204)
        pytest.fail(f"unexpected POST {endpoint}")


@pytest.fixture
def server(monkeypatch):
    def reject_socket(*args, **kwargs):
        pytest.fail("unexpected real network call")

    monkeypatch.setattr(socket.socket, "connect", reject_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_socket)
    fake = QBServer()
    monkeypatch.setattr(requests.Session, "request", lambda _session, *a, **kw: fake.request(*a, **kw))
    return fake


@pytest.fixture
def client():
    client = qb.QBittorrentClient("http://qb.invalid", api_key="fixture-token")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def saved_db(server, monkeypatch):
    with isolated_test_database() as path:
        monkeypatch.setenv("QB_URL", "http://qb.invalid")
        monkeypatch.setenv("QB_API_KEY", "fixture-token")
        monkeypatch.setenv("OFFLINE_MAGNET_ENABLED", "true")
        yield path


@pytest.fixture
def cloud(monkeypatch):
    fake = FakeSelectionClient(RESOLVE_SUBFILES_FIXTURE)
    fake.create_dir = Mock(return_value="fixture-staging")
    fake.close = Mock()
    monkeypatch.setattr(fake, "credential_generation", 1, raising=False)
    factory = Mock(return_value=fake)
    factory.normalize_offline_files.side_effect = GuangYaClient.normalize_offline_files
    monkeypatch.setattr(offline, "GuangYaClient", factory)
    monkeypatch.setattr(downloads, "GuangYaClient", factory)
    monkeypatch.setattr(dispatcher, "GuangYaClient", factory)
    return fake


def selected_item(*, both=False):
    item = replace(downloads.direct_url_input(MAGNET), qb_selection=SELECTION)
    if not both:
        return item
    manifest = downloads.inspect_offline_download(item)
    file = next(file for file in manifest["files"] if file["name"] == VIDEO)
    return replace(item,
                   qb_selection=qb.QBFileSelection(files=((file["name"], file["size"]),)),
                   offline_selection=offline.OfflineFileSelection((file["index"],), manifest["manifest_digest"]))


@pytest.mark.parametrize("v2", [False, True])
def test_owned_stopped_task_uses_verified_qb_indexes(server, client, v2):
    url, infohash = MAGNET, HASH
    if v2:
        server.v2_hash = server.infohash + "c" * 24
        infohash = server.v2_hash
        url = f"magnet:?xt=urn:btmh:1220{infohash}"
    selection = qb.QBFileSelection(files=((f"Season 1/{VIDEO}", VIDEO_SIZE),))
    result = client.add_selected_magnet_detailed(url, infohash=infohash, selection=selection)
    assert result == qb.TorrentAddResult(True, task_ids=(HASH,))
    assert server.mutations == ["add", "prioritize", "start"]


@pytest.mark.parametrize(("case", "failure"), [
    ("old_api", "qb_selection_unsupported"), ("existing", "qb_selection_existing"),
    ("merge_trackers", "qb_selection_merge_trackers"), ("metadata_timeout", "qb_selection_metadata_unavailable"),
    ("wrong_size", "qb_selection_manifest_unverified"), ("ambiguous_name", "qb_selection_manifest_unverified"),
])
def test_preflight_refuses_unsafe_selection_before_add(server, client, monkeypatch, case, failure):
    if case == "old_api":
        server.version = "2.11.8"
    elif case == "existing":
        server.task = {"hash": HASH, "tags": "existing", "state": "downloading", "files": copy.deepcopy(server.files)}
    elif case == "merge_trackers":
        server.merge_trackers = True
    elif case == "metadata_timeout":
        server.metadata_pending = True
        monkeypatch.setattr(qb, "_QB_METADATA_WAIT_SECONDS", 0)
    elif case == "wrong_size":
        server.files[1]["size"] += 1
    elif case == "ambiguous_name":
        server.files[2].update(name=f"Other Season/{VIDEO}", size=VIDEO_SIZE)
    old_task = copy.deepcopy(server.task)
    result = client.add_selected_magnet_detailed(MAGNET, infohash=HASH, selection=SELECTION)
    assert result.failure_code == failure
    assert server.mutations == []
    assert server.task == old_task


@pytest.mark.parametrize(("case", "mutations", "failure"), [
    ("foreign", ["add"], "qb_selection_outcome_unknown"),
    ("unstopped", ["add", "delete"], "qb_selection_verification_failed"),
    ("payload_present", ["add", "delete"], "qb_selection_verification_failed"),
    ("priority_noop", ["add", "prioritize", "delete"], "qb_selection_verification_failed"),
    ("changed_owner", ["add", "prioritize"], "qb_selection_outcome_unknown"),
])
def test_failed_verification_never_starts_or_mutates_a_replacement(server, client, case, mutations, failure):
    def replace_owner():
        assert server.task is not None
        server.task["tags"] = "replaced-by-other-client"

    server.racing_task = case == "foreign"
    server.unstopped_task = case == "unstopped"
    server.premature_payload = int(case == "payload_present")
    server.ignore_priorities = case == "priority_noop"
    if case == "changed_owner":
        server.after_prioritize.side_effect = replace_owner
    result = client.add_selected_magnet_detailed(MAGNET, infohash=HASH, selection=SELECTION)
    assert not result.ok and result.failure_code == failure
    assert server.mutations == mutations


def test_both_uses_real_provider_selection_and_retries_only_failed_backend(saved_db, server, cloud):
    item = selected_item(both=True)
    _, snapshot = downloads.preview_direct_download(item, "both")
    assert server.mutations == [] and cloud.selection_calls == []
    server.version = "2.11.8"
    first = downloads.submit_direct_download(
        item, "both", origin="agent", expected_snapshot=json.loads(json.dumps(snapshot)),
    )
    rid = first["request_id"]
    assert (first["status"], first["succeeded"], first["failed"]) == ("partial", ["guangya"], ["qb"])
    assert [call["file_indexes"] for call in cloud.selection_calls] == [[0]]
    assert cloud.legacy_calls == []

    db.init_db()
    server.version = "2.15.1"
    retry = dispatcher.resubmit_download_request(rid, "qb")
    assert retry["ok"] and retry["request_id"] == rid and not retry["created"]
    assert server.mutations == ["add", "prioritize", "start"]
    assert len(cloud.selection_calls) == 1
    dup = downloads.submit_direct_download(item, "both", origin="agent", expected_previous_id=0)
    assert dup["duplicate"] and dup["request_id"] == rid
    row = assert_present(repo.get_download_request(rid))
    assert (row["qb_status"], row["gy_status"]) == ("submitted", "submitted")


@pytest.mark.parametrize("change", ["endpoint", "readded", "path"])
def test_selection_receipt_binds_instance_before_first_poll(saved_db, server, monkeypatch, change):
    server.after_prioritize.side_effect = lambda: server.task.update(
        name="Release", added_on=1700000000, content_path="/downloads/Release",
    )
    result = downloads.submit_direct_download(selected_item(), "qb", origin="web")
    row = assert_present(repo.get_download_request(result["request_id"]))
    original = qb.TorrentTask.from_info(server.task)
    url = "http://qb.invalid"
    assert row["qb_completion_identity"] == qb_torrent_identity(original, url)
    if change == "endpoint":
        url = "http://other.invalid"
    elif change == "readded":
        server.task["added_on"] += 1
    else:
        server.task["content_path"] = "/downloads/Another"
    monkeypatch.setattr(DownloadTracker, "_notify_completion", Mock())
    snapshot = _QBTaskIndex([qb.TorrentTask.from_info(server.task)], downloader_url=url)
    DownloadTracker()._update_request(row, snapshot, [], gy_available=False)
    saved = assert_present(repo.get_download_request(row["id"]))
    assert saved["qb_status"] == saved["status"] == "manual_review"
    assert saved["qb_completion_identity"] == row["qb_completion_identity"]
    assert server.mutations == ["add", "prioritize", "start"]


def test_qb_only_terminal_retry_preserves_file_scope_in_successor(saved_db, server):
    server.version = "2.11.8"
    first = downloads.submit_direct_download(selected_item(), "qb", origin="web")
    rid = first["request_id"]
    assert first["status"] == "failed" and "2.11.9" in first["error"]
    first_row = assert_present(repo.get_download_request(rid))
    assert not dispatcher.download_resubmit_capabilities(first_row)["guangya"]["enabled"]
    db.init_db()
    server.version = "2.15.1"
    retry = dispatcher.resubmit_download_request(rid, "qb")
    assert retry["ok"] and retry["created"] and retry["request_id"] != rid
    successor = assert_present(repo.get_download_request(retry["request_id"]))
    assert successor["gy_offline_selection"] == first_row["gy_offline_selection"]
    assert server.mutations == ["add", "prioritize", "start"]


def test_direct_preview_fences_changed_selection_and_concurrent_pending_whole_request(saved_db, server):
    selected = selected_item()
    _, snapshot = downloads.preview_direct_download(selected, "qb")
    different = replace(selected, qb_selection=qb.QBFileSelection(files=(("sample.mp4", 104857600),)))
    with pytest.raises(downloads.DownloadSnapshotChanged):
        downloads.submit_direct_download(different, "qb", origin="web", expected_snapshot=snapshot)
    whole = replace(selected, qb_selection=None)
    pending = dispatcher.create_request(whole, "", "", origin="web")
    duplicate = downloads.submit_direct_download(whole, "qb", origin="web", expected_previous_id=0)
    assert duplicate["duplicate"] and duplicate["request_id"] == pending["id"]
    assert assert_present(repo.get_download_request(pending["id"]))["status"] == "pending"
    assert not server.got_metadata and server.mutations == []


def test_uncertain_start_preserves_manual_review_instead_of_adopting_by_hash(saved_db, server):
    server.lose_start_reply = True
    item = selected_item()
    first = downloads.submit_direct_download(item, "qb", origin="web")
    assert first["status"] == "manual_review" and first["unknown_targets"] == ["qb"]
    rid = first["request_id"]
    db.init_db()
    row = assert_present(repo.get_download_request(rid))
    assert (row["qb_status"], row["qb_task_id"]) == ("manual_review", HASH)
    assert all(candidate["id"] != rid for candidate in repo.list_active_download_requests())
    assert downloads.submit_direct_download(item, "qb", origin="web")["duplicate"]
    assert server.mutations == ["add", "prioritize", "start"]


def test_cancel_after_priority_cleanup_never_starts(saved_db, server):
    def check_cancelled():
        if server.after_prioritize.called:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        downloads.submit_direct_download(selected_item(), "qb", origin="web", check_cancelled=check_cancelled)
    assert server.mutations == ["add", "prioritize", "delete"]
    with db.get_conn() as conn:
        assert conn.execute("SELECT qb_status, qb_task_id FROM download_requests").fetchone()["qb_status"] == "failed"
    assert server.task is None


def test_nsfw_destination_and_telegram_identity_are_frozen_for_selected_submission(saved_db, server, cloud, monkeypatch):
    item = replace(selected_item(both=True), qb_selection=None)
    source = {"id": "fixture-nsfw", "name": "测试专用来源"}
    monkeypatch.setattr(organize_sources, "find_nsfw_download_source", lambda source_id: source if source_id == source["id"] else None)
    monkeypatch.setattr(organize_sources, "list_nsfw_download_sources", lambda: [source])
    _, snapshot = downloads.preview_direct_download(item, "guangya", nsfw_source_id=source["id"])
    assert snapshot["offline_destination"]["gy_target_dir"] == source["id"]
    result = downloads.submit_direct_download(
        item, "guangya", origin="telegram", chat_id="fixture-chat", user_id="fixture-user",
        nsfw_source_id=source["id"], expected_snapshot=snapshot, expected_previous_id=0,
    )
    row = assert_present(repo.get_download_request(result["request_id"]))
    assert (row["chat_id"], row["user_id"], row["message_id"]) == ("fixture-chat", "fixture-user", "")
    assert (row["gy_requested_target_dir"], row["gy_status"]) == (source["id"], "submitted")
    assert server.mutations == [] and [call["file_indexes"] for call in cloud.selection_calls] == [[0]]
