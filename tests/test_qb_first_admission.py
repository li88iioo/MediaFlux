"""qB 真实入队边界在本地 HTTP 替身、SQLite 与临时媒体文件下的回归。"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from app import database as db
from app.clients.qbittorrent import QBittorrentClient, TorrentTask
from app.modules import download_dispatcher as dispatch, download_tracker as tracking
from app.modules import local_media_scheduler as scheduling, qb_control, telegram_topic_routing
from app.repositories import download_requests as ledger, local_media as media
from tests.support import isolated_test_database


QB = {"url": "http://qb.invalid", "api_key": "offline-fixture"}


class Wire:
    def __init__(self, monkeypatch):
        self.reply = "Ok."
        self.status = 200
        self.adds = []
        self.tasks = []
        self.info_status = 200
        self.deletes = []
        self.logins = 0
        config = {"QB_URL": QB["url"], "QB_API_KEY": QB["api_key"]}
        for module in (dispatch, tracking):
            monkeypatch.setattr(module, "get", lambda key, default="": config.get(key, default))
        monkeypatch.setattr(requests.Session, "request", self.request)

    def request(self, method, url, **options):
        parsed = urlsplit(url)
        assert parsed.hostname == "qb.invalid"
        response = requests.Response()
        response.url = url
        status = 200
        if (method, parsed.path) == ("POST", "/api/v2/auth/login"):
            self.logins += 1
            body = "Ok."
        elif (method, parsed.path) == ("POST", "/api/v2/torrents/add"):
            self.adds.append(options["data"].copy())
            status, body = self.status, self.reply
        elif (method, parsed.path) == ("GET", "/api/v2/torrents/info"):
            selected = (options.get("params") or {}).get("hashes")
            status = self.info_status
            body = [task for task in self.tasks if not selected or task["hash"] == selected]
        elif (method, parsed.path) == ("POST", "/api/v2/torrents/delete"):
            assert options["data"]["deleteFiles"] == "false"
            deleted = options["data"]["hashes"]
            self.deletes.append(deleted)
            self.tasks = [task for task in self.tasks if task["hash"] != deleted]
            body = ""
        else:
            raise AssertionError((method, parsed.path))
        response.status_code = status
        response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        return response


@pytest.fixture
def pipeline(monkeypatch):
    with isolated_test_database("qb-first-admission.db"):
        wire = Wire(monkeypatch)
        unused = Mock(side_effect=AssertionError("验收止于入队"))
        scheduler = scheduling.LocalMediaScheduler(service=unused, qb_factory=unused)
        monkeypatch.setattr(scheduling, "get_local_media_scheduler", lambda: scheduler)
        for name in ("_run_staging_reconciliation_if_due", "_run_torrent_data_cleanup_if_due", "_notify_completion"):
            monkeypatch.setattr(tracking.DownloadTracker, name, lambda *args: 0)
        yield wire
        assert not unused.mock_calls
        assert not any(media.list_local_media_operation_steps(task.id) for task in media.list_local_media_tasks())


def _source(root: Path, prefix: str) -> int:
    root.mkdir(exist_ok=True)
    archive = root.with_name(root.name + "-archive")
    archive.mkdir()
    source_id = media.create_local_media_source(root.name, "configured:qb", prefix, str(root), enabled=True)
    media.upsert_local_library_target(source_id, "default", str(archive))
    return source_id


def _seed(number: int, directory: str, relative: str = "Demo.mkv") -> dict:
    return {"hash": f"{number:040x}", "name": "Demo.mkv", "progress": 1.0, "state": "uploading",
            "save_path": directory, "content_path": f"{directory}/{relative}", "added_on": 1700000000}


def _request(seed, *, owner: tuple[str, str] = ("", "")) -> int:
    item = dispatch.DownloadInput("magnet", "Demo", source_value=f"magnet:?xt=urn:btih:{seed['hash']}")
    chat_id, user_id = owner
    request = dispatch.create_request(item, chat_id, "", "telegram" if chat_id else "web", user_id=user_id)
    assert request["created"]
    return request["id"]


def _submit(wire: Wire, seed: dict, *, save_path: str | None = None, runtime=QB) -> int:
    rid = _request(seed)
    accepted = dispatch.dispatch_request(rid, "qb", qb_runtime_config=runtime,
                                         qb_save_path=seed["save_path"] if save_path is None else save_path)
    assert accepted["ok"], accepted
    seed["tags"] = wire.adds[-1].get("tags", "")
    return rid


def _row(rid):
    row = ledger.get_download_request(rid)
    assert row is not None
    return row


@pytest.mark.parametrize("shape", ["native", "pending", "legacy"])
@pytest.mark.parametrize("scenario", ["replacement-other-root", "same-root-same-second", "real-late"])
def test_first_admission_requires_proof_even_after_empty_poll(tmp_path, pipeline, shape, scenario):
    a, b = tmp_path / "a", tmp_path / "b"
    source_id = _source(a, "/q/a")
    _source(b, "/q/b")
    for root in (a, b):
        (root / "Demo.mkv").write_bytes(root.name.encode())
    wire = pipeline
    original = _seed(10, "/q/a")
    if shape == "native":
        wire.reply = {"success_count": 1, "added_torrent_ids": [original["hash"]]}
    elif shape == "pending":
        wire.status, wire.reply = 202, {"pending_count": 1}
    runtime = {"url": QB["url"], "username": "fixture", "password": "fixture"} if shape == "legacy" else QB
    rid = _submit(wire, original, runtime=runtime)
    assert wire.adds[-1]["savepath"] == "/q/a"
    assert _row(rid)["qb_status"] == "submitted"
    tracking.DownloadTracker().run_once()
    assert _row(rid)["qb_task_missing_since"] and not media.list_local_media_tasks()
    if scenario == "replacement-other-root":
        wire.tasks = [dict(original, tags="", save_path="/q/b", content_path="/q/b/Demo.mkv")]
    elif scenario == "same-root-same-second":
        wire.tasks = [dict(original, tags="")]
    else:
        # The instance binds while qB still uses a hash as its temporary content name.
        wire.tasks = [dict(original, state="metaDL", content_path="/q/a/" + original["hash"])]
        tracking.DownloadTracker().run_once()
        assert _row(rid)["qb_completion_identity"].startswith("instance:")
        wire.tasks = [dict(original, state="checkingUP")]
        tracking.DownloadTracker().run_once()
        assert not media.list_local_media_tasks()
        wire.tasks = [original]
    db.init_db()
    tracking.DownloadTracker().run_once()
    row = _row(rid)
    tasks = media.list_local_media_tasks()
    if scenario == "real-late":
        assert row["qb_status"] == "completed" and len(tasks) == 1
        assert tasks[0].source_id == source_id and Path(tasks[0].content_path) == a / "Demo.mkv"
    else:
        assert row["qb_status"] == "manual_review" and not row["local_import_target"] and not tasks
    assert len(wire.adds) == 1 and not wire.deletes
    assert wire.logins == (1 if shape == "legacy" else 0)
    assert (a / "Demo.mkv").read_bytes() == b"a" and (b / "Demo.mkv").read_bytes() == b"b"


@pytest.mark.parametrize("mode", ["missing-tags-field", "wrong-tagged-path", "windows", "unc", "no-save-path"])
def test_first_admission_checks_explicit_directory_and_allows_normalized_paths(tmp_path, pipeline, mode):
    wire = pipeline
    root = tmp_path / "incoming"
    requested, remote = {
        "windows": ("d:/incoming/Series/", "D:\\Incoming\\SERIES"),
        "unc": ("//qhost/share/Series/", "\\\\QHost\\Share\\SERIES"),
        "no-save-path": ("", "/remote/Series"),
    }.get(mode, ("/q/a", "/q/b" if mode == "wrong-tagged-path" else "/q/a"))
    source_id = _source(root, "" if not requested else remote)
    (root / "Demo.mkv").write_bytes(b"untouched")
    seed = _seed(11, remote)
    if mode in {"windows", "unc"}:
        seed["content_path"] = remote + "\\Demo.mkv"
    rid = _submit(wire, seed, save_path=requested)
    assert seed["tags"] not in asdict(TorrentTask.from_info(seed)).values()
    if mode == "missing-tags-field":
        wire.tasks = [{key: value for key, value in seed.items() if key != "tags"}]
        tracking.DownloadTracker().run_once()
        assert _row(rid)["qb_task_missing_since"] and not media.list_local_media_tasks()
    wire.tasks = [seed]
    tracking.DownloadTracker().run_once()
    if mode == "wrong-tagged-path":
        assert _row(rid)["qb_status"] == "manual_review" and not media.list_local_media_tasks()
    else:
        assert _row(rid)["qb_status"] == "completed"
        assert media.list_local_media_tasks()[0].source_id == source_id
    assert len(wire.adds) == 1 and (root / "Demo.mkv").read_bytes() == b"untouched"


def test_qb_removal_can_match_tag_before_the_first_tracker_poll(pipeline):
    wire = pipeline
    seed = _seed(12, "/qb")
    rid = _submit(wire, seed)
    wire.tasks = [seed]
    client = QBittorrentClient(**QB)
    try:
        with qb_control.qb_control_write_lease():
            assert qb_control.remove_qb_tasks(client, [seed["hash"]])
    finally:
        client.close()
    tracking.DownloadTracker().run_once()
    assert _row(rid)["qb_status"] == "cancelled" and not media.list_local_media_tasks()
    assert wire.deletes == [seed["hash"]]


@pytest.mark.parametrize("parent_first", [True, False])
@pytest.mark.parametrize("replace_waiting", [True, False])
def test_same_source_parent_child_waits_then_revalidates(tmp_path, pipeline, parent_first, replace_waiting):
    root = tmp_path / "inbox"
    source_id = _source(root, "/qb")
    folder = root / "Bundle"
    folder.mkdir()
    for name in ("One.mkv", "Demo.mkv"):
        (folder / name).write_bytes(name.encode())
    wire = pipeline
    parent, child = _seed(21, "/qb", "Bundle"), _seed(22, "/qb", "Bundle/Demo.mkv")
    first, waiting = (parent, child) if parent_first else (child, parent)
    first_id = _submit(wire, first)
    wire.tasks = [first]
    tracking.DownloadTracker().run_once()
    waiting_id = _submit(wire, waiting)
    wire.tasks.append(waiting)
    tracking.DownloadTracker().run_once()
    assert _row(waiting_id)["local_import_status"] == "pending"
    assert not _row(waiting_id)["local_import_target"] and _row(waiting_id)["local_import_attempts"] == 0
    assert len(media.list_local_media_tasks()) == 1
    overlap = folder / "Demo.mkv" if parent_first else folder
    with pytest.raises(ValueError, match="范围重叠"):
        media.admit_local_media_task(source_id, "", str(overlap), trigger="manual")
    client = QBittorrentClient(**QB)
    try:
        with qb_control.qb_control_write_lease():
            assert qb_control.remove_qb_tasks(client, [first["hash"]])
    finally:
        client.close()
    assert _row(first_id)["local_import_status"] == "cancelled"
    if replace_waiting:
        wire.tasks = [dict(waiting, added_on=waiting["added_on"] + 1, tags="")]
    db.init_db()
    tracking.DownloadTracker().run_once()
    row = _row(waiting_id)
    assert row["local_import_attempts"] == 0
    if replace_waiting:
        assert row["local_import_status"] == "failed" and not row["local_import_target"]
    else:
        assert row["local_import_target"].startswith("local-media-task:")
        assert any(task.qb_hash == waiting["hash"] for task in media.list_local_media_tasks())
    assert len(wire.adds) == 2 and wire.deletes == [first["hash"]]
    assert (folder / "Demo.mkv").read_bytes() == b"Demo.mkv"


def test_cross_source_parent_child_remains_configuration_conflict(tmp_path, pipeline):
    root = tmp_path / "inbox"
    _source(root, "/qb")
    folder = root / "Bundle"
    folder.mkdir()
    _source(folder, "/second")
    (folder / "Demo.mkv").write_bytes(b"unchanged")
    wire = pipeline
    parent, child = _seed(25, "/qb", "Bundle"), _seed(26, "/second")
    _submit(wire, parent)
    rid = _submit(wire, child)
    wire.tasks = [parent, child]
    tracking.DownloadTracker().run_once()
    row = _row(rid)
    assert row["local_import_status"] == "failed" and "范围重叠" in row["local_import_error"]
    assert len(media.list_local_media_tasks()) == 1 and not row["local_import_target"]


@pytest.mark.parametrize("observed", ["checkingUP", "uploading", "missingFiles", "unavailable", "incomplete", "replaced", "gone"])
def test_explicit_retry_rechecks_a_known_failed_instance(pipeline, observed):
    wire = pipeline
    seed = _seed(31, "/qb")
    rid = _submit(wire, seed)
    wire.tasks = [dict(seed, progress=0.4, state="downloading")]
    tracking.DownloadTracker().run_once()
    wire.tasks = [dict(seed, progress=0.4, state="error")]
    tracking.DownloadTracker().run_once()
    assert _row(rid)["qb_status"] == "failed"
    wire.tasks = [dict(seed, state=observed)]
    if observed == "unavailable":
        wire.info_status = 503
    elif observed == "incomplete":
        wire.tasks = [dict(seed, state="checkingUP", content_path="")]
    elif observed == "replaced":
        wire.tasks = [dict(seed, added_on=seed["added_on"] + 1, state="uploading")]
    elif observed == "gone":
        wire.tasks = []
    result = dispatch.resubmit_download_request(rid, "qb", qb_runtime_config=QB)
    if observed in {"checkingUP", "uploading", "unavailable", "incomplete"}:
        assert not result["ok"] and len(wire.adds) == 1
        assert _row(rid)["qb_status"] == "failed" and not media.list_local_media_tasks()
    else:
        assert result["ok"] and len(wire.adds) == 2


@pytest.mark.parametrize("topic", [0, 89])
def test_topic_binding_follows_accepted_receipt_and_owned_supplement(pipeline, monkeypatch, topic):
    wire = pipeline
    owner = ("-551", "101")
    rid = _request(_seed(41, "/qb"), owner=owner)
    telegram_topic_routing.bind_download_request_thread(rid, 15)
    # The new topic first becomes visible with an accepted backend receipt.
    assert telegram_topic_routing.download_request_thread(rid) == 15
    outcome = dispatch.dispatch_request(rid, "qb", qb_runtime_config=QB, telegram_thread_id=topic,
                                        telegram_owner=owner)
    assert outcome["ok"] and len(wire.adds) == 1
    assert telegram_topic_routing.download_request_thread(rid) == (topic or None)
    remote = Mock(return_value={"ok": True, "task_id": "accepted-cloud", "task_ids": ["accepted-cloud"]})
    monkeypatch.setattr(dispatch, "_submit_guangya", remote)
    for other in ((owner[0], "104"), ("-552", owner[1])):
        denied = dispatch.dispatch_missing_targets(rid, "guangya", telegram_thread_id=60, telegram_owner=other)
        assert denied["handled"] and not denied["ok"] and not _row(rid)["gy_status"]
    remote.assert_not_called()
    result = dispatch.dispatch_missing_targets(rid, "guangya", telegram_thread_id=60, telegram_owner=owner)
    assert result["ok"] and _row(rid)["gy_status"] == "submitted"
    remote.assert_called_once()
    assert telegram_topic_routing.download_request_thread(rid) == (topic or None)


def test_rejected_qb_keeps_existing_topic(pipeline):
    wire = pipeline
    owner = ("-551", "101")
    rid = _request(_seed(42, "/qb"), owner=owner)
    telegram_topic_routing.bind_download_request_thread(rid, 15)
    wire.reply = "Fails."
    result = dispatch.dispatch_request(rid, "qb", qb_runtime_config=QB, telegram_thread_id=0, telegram_owner=owner)
    assert not result["ok"] and _row(rid)["qb_status"] == "failed" and len(wire.adds) == 1
    assert telegram_topic_routing.download_request_thread(rid) == 15
