"""以真实 HTTP、SQLite 和临时文件核对目录归属及未确认上传。"""

from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.main import create_app
from app.modules import gcid_import, guangya_gcid
from app.routes import guangya_api, tools_api
from tests.support import initialized_web_runtime
from tests.test_config_empty_values_api import login
from tests.test_gcid_import_api import _manifest
from tests.test_guangya_gcid import _CANCEL, _FLASH, _MISS, _PENDING, _STATUS, _TOKEN, _Drive

DIRS = "/api/guangya/dirs"
EXPORT = "/api/tools/gcid/export"
IMPORT = "/api/tools/gcid/import"


class _FileDrive(_Drive):
    logged_in = True
    generate_gcid_json = GuangYaClient.generate_gcid_json

    def __init__(self, root: Path, account: str):
        super().__init__()
        self.files.clear()
        self.root = root
        self.root.mkdir()
        self.account = account
        self.pending: set[str] = set()

    def close(self):
        pass

    def share_account_key(self):
        return self.account

    def path(self, file_id: str) -> Path:
        if file_id == "0":
            return self.root
        item = self.files[file_id]
        return self.path(item.parent_id) / item.name

    def put(self, file_id, name, parent="0", *, contents=None, gcid=""):
        directory = contents is None
        self.files[file_id] = GuangYaFile(file_id, name, directory, len(contents or b""), gcid, parent)
        if directory:
            self.path(file_id).mkdir()
        else:
            actual = self.path(file_id)
            actual.parent.mkdir(parents=True, exist_ok=True)
            actual.write_bytes(contents)

    def issue(self, task_id):
        self.pending.add(task_id)
        return {"code": 0, "data": {"taskId": task_id}}

    def land(self, file_id, contents, *, task_id=None):
        body = next(body for operation, body in reversed(self.calls) if operation == _TOKEN)
        self.put(file_id, body["name"], body["parentId"] or "0", contents=contents, gcid=body["res"]["gcid"])
        if task_id:
            self.pending.remove(task_id)
        return {"code": 156 if task_id is None else 0, "data": {"fileId": file_id}}

    def uploads(self):
        return [body for operation, body in self.calls if operation == _TOKEN]


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    a = _FileDrive(tmp_path / "A", "a" * 64)
    b = _FileDrive(tmp_path / "B", "b" * 64)
    current = [a]
    for module in (tools_api, guangya_api, gcid_import):
        monkeypatch.setattr(module, "GuangYaClient", lambda: current[0])
    monkeypatch.setattr(guangya_gcid, "sleep", lambda _seconds: None)
    monkeypatch.setattr(gcid_import.notifier, "notify_gcid_import_started", lambda **_: None)
    monkeypatch.setattr(gcid_import.notifier, "notify_gcid_import_finished", lambda **_: None)
    with initialized_web_runtime():
        yield a, b, current


@contextmanager
def _web():
    gcid_import.reset_runtime_state()
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield client, login(client)


def _picker(client):
    response = client.get(DIRS, params={"parent_id": "0", "gcid": True})
    assert response.status_code == 200, response.text
    return response.json()


def _preview(client, headers, manifest, directory, proof):
    return client.post(IMPORT + "/preview", headers=headers, json={
        "manifest": manifest, "target_dir_id": directory, "directory_selection": proof,
    })


def _run(client, headers, preview, token):
    return client.post(IMPORT + "/run", headers=headers, json={
        "preview_id": preview["preview_id"], "target_dir_id": preview["target_dir_id"],
        "manifest_digest": preview["manifest_digest"], "operation_token": token, "confirm": "GCID",
    })


def _retry(client, headers, task_id, token, *, verify_only=False):
    return client.post(f"{IMPORT}/{task_id}/retry", headers=headers, json={
        "operation_token": token, "confirm": "GCID", "verify_only": verify_only,
    })


def _ready(client, task_id):
    deadline = monotonic() + 5
    task = client.get(EXPORT).json()["task"]
    while task["status"] == "running" and monotonic() < deadline:
        sleep(0.01)
        task = client.get(EXPORT).json()["task"]
    assert task["status"] == "ready", task
    result = client.get(f"{EXPORT}/{task_id}/download")
    assert result.status_code == 200, result.text
    return result.json()["files"]


def test_picker_proof_binds_root_owner_account_and_directory_for_export_and_import(cloud):
    a, b, current = cloud
    a.put("shared", "A 独有目录")
    a.put("a-film", "只在 A.mkv", "shared", contents=b"A", gcid="a" * 40)
    b.put("shared", "B 独有目录")
    b.put("b-film", "只在 B.mkv", "shared", contents=b"B", gcid="b" * 40)
    manifest = _manifest([{"path": "导入.mkv", "size": 6, "gcid": "d" * 40}])

    with _web() as (client, headers):
        picked = _picker(client)
        proof_a = picked["directory_selection"]
        assert [item["name"] for item in picked["items"]] == ["A 独有目录"]

        def export(proof):
            return client.post(EXPORT, headers=headers, json={
                "source_dir_id": "0", "source_name": "根目录", "directory_selection": proof,
            })

        initial = export(proof_a)
        assert initial.status_code == 202, initial.text
        job_a = initial.json()["task"]["id"]
        assert [file["path"] for file in _ready(client, job_a)] == ["A 独有目录/只在 A.mkv"]
        old_preview = _preview(client, headers, manifest, "0", proof_a).json()

        current[0] = b
        stale_navigation = client.get(DIRS, params={"parent_id": "shared", "gcid": True, "gcid_scope": picked["gcid_scope"]})
        assert stale_navigation.status_code == 409
        assert export(proof_a).status_code == 409
        assert _preview(client, headers, manifest, "0", proof_a).status_code == 409
        assert _run(client, headers, old_preview, "old-preview").status_code == 409
        assert not b.calls and not db.list_gcid_import_tasks()

        proof_b = _picker(client)["directory_selection"]
        assert proof_a != proof_b
        assert export(proof_b).status_code == 409  # 原导出槽位仍属于 A。
        assert client.delete(f"{EXPORT}/{job_a}", headers=headers).status_code == 200
        assert _preview(client, headers, manifest, "shared", proof_b).status_code == 409
        with TestClient(client.app, raise_server_exceptions=False) as other:
            other_headers = login(other)
            assert _preview(other, other_headers, manifest, "0", proof_b).status_code == 409

        fresh = export(proof_b)
        assert fresh.status_code == 202, fresh.text
        assert [file["path"] for file in _ready(client, fresh.json()["task"]["id"])] == ["B 独有目录/只在 B.mkv"]
        selected = _preview(client, headers, manifest, "0", proof_b)
        assert selected.status_code == 200, selected.text
        b.reply(_TOKEN, lambda: b.land("imported", b"import"))
        result = _run(client, headers, selected.json(), "fresh-preview")
        assert result.status_code == 200, result.text
        assert result.json()["task"]["status"] == "success"
        assert (b.root / "导入.mkv").read_bytes() == b"import"
        assert not (a.root / "导入.mkv").exists() and not a.uploads()


@pytest.mark.parametrize("cancel_ack", [False, True], ids=["cancel-unknown", "cancel-confirmed"])
def test_cold_retry_uses_original_upload_and_target_evidence(cloud, cancel_ack):
    a, b, current = cloud
    a.put("target", "导入目录")
    manifest = _manifest([
        {"path": "Season 1/同名.mkv", "size": 5, "gcid": "a" * 40},
        {"path": "Season 2/同名.mkv", "size": 6, "gcid": "B" * 40},
    ])

    with _web() as (client, headers):
        selected = _picker(client)["items"][0]
        preview = _preview(client, headers, manifest, "target", selected["directory_selection"])
        assert preview.status_code == 200, preview.text
        a.reply(_TOKEN, lambda: a.land("first", b"first"))
        a.reply(_TOKEN, lambda: a.issue("original-season-two"))
        a.reply(_FLASH, _MISS)
        for _ in range(4):
            a.reply(_STATUS, _PENDING)

        def cancel():
            if not cancel_ack:
                return {"code": 503}
            a.pending.remove("original-season-two")
            return {"code": 0, "data": {"taskIds": ["original-season-two"]}}

        a.reply(_CANCEL, cancel, status=200 if cancel_ack else 503)
        response = _run(client, headers, preview.json(), "initial-import")
        assert response.status_code == 200, response.text
        initial = response.json()["task"]
        rows = db.list_gcid_import_items(initial["id"])
        assert (initial["success_count"], initial["unknown_count"], initial["can_retry"]) == (1, int(not cancel_ack), cancel_ack)
        assert initial["status"] == ("partial_success" if cancel_ack else "verification_required")
        assert [row["status"] for row in rows] == ["success", "failed" if cancel_ack else "running"]
        assert (a.path("target") / "Season 1/同名.mkv").read_bytes() == b"first"
        assert not (a.path("target") / "Season 2/同名.mkv").exists()
        assert len(a.uploads()) == 2

    with _web() as (client, headers):
        task_id = initial["id"]
        assert client.get(IMPORT + "/tasks").json()["tasks"] == [initial]
        if cancel_ack:
            assert not a.pending
            a.reply(_TOKEN, lambda: a.land("second", b"second"))
            result = _retry(client, headers, task_id, "new-retry")
            assert len(a.uploads()) == 3
        else:
            before = client.delete(IMPORT + "/tasks", headers=headers)
            assert before.json() == {"deleted": 0, "retained": 1}
            current[0] = b
            assert _retry(client, headers, task_id, "wrong-account", verify_only=True).status_code == 409
            assert not b.calls
            current[0] = a
            a.reply(_STATUS, _PENDING)
            waiting = _retry(client, headers, task_id, "first-check")
            assert waiting.status_code == 200, waiting.text
            assert waiting.json()["task"] == initial
            assert a.pending == {"original-season-two"}
            assert [body for op, body in a.calls if op == _STATUS][-1] == {"taskId": "original-season-two"}
            assert len(a.uploads()) == 2 and not a.replies

            a.land("second", b"second", task_id="original-season-two")
            result = _retry(client, headers, task_id, "new-retry", verify_only=True)
            assert len(a.uploads()) == 2
        assert result.status_code == 200, result.text
        assert result.json()["task"]["status"] == "success"
        assert not result.json()["replayed"]
        again = _retry(client, headers, task_id, "new-retry")
        assert again.json() == {**result.json(), "replayed": True}
        restored = db.list_gcid_import_items(task_id)
        assert [(r["id"], r["remote_file_id"]) for r in restored] == [(rows[0]["id"], "first"), (rows[1]["id"], "second")]
        assert (a.path("target") / "Season 2/同名.mkv").read_bytes() == b"second"
        assert not a.pending and not a.replies


def test_old_failed_cancellation_is_never_retried_without_original_upload_evidence(cloud):
    drive, _, _ = cloud
    drive.put("target", "导入目录")
    task_id = db.create_gcid_import_task(
        operation_token="legacy", manifest_digest="a" * 64, target_dir_id="target",
        file_count=1, total_size=6, target_account_key=drive.account, items=[{
            "path": "影片.mkv", "size": 6, "gcid": "a" * 40, "status": "failed",
            "error": "文件未确认写入，未能取消云端上传任务，请检查目标目录",
        }],
    )
    db.update_gcid_import_task(task_id, status="failed", failed_count=1)
    with _web() as (client, headers):
        assert client.delete(IMPORT + "/tasks", headers=headers).json() == {"deleted": 0, "retained": 1}
        response = _retry(client, headers, task_id, "retry-old-ui")
        assert response.status_code == 200, response.text
        task = response.json()["task"]
        assert (task["status"], task["unknown_count"], task["can_retry"]) == ("verification_required", 1, False)
        assert not drive.uploads()

    with _web() as (client, headers):
        drive.put("landed", "影片.mkv", "target", contents=b"second", gcid="a" * 40)
        response = _retry(client, headers, task_id, "explicit-verification", verify_only=True)
        assert response.status_code == 200, response.text
        assert response.json()["task"]["status"] == "success"
        assert len(drive.uploads()) == 0 and (drive.path("target") / "影片.mkv").read_bytes() == b"second"
