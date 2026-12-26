"""原生磁力批选使用真实 API、下载准入和 SQLite，仅替换下载服务。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import config
from app import database as db
from app.indexers import downloads
from app.main import create_app
from app.modules import magnet_batch as batch
from app.repositories import download_requests as repo
from tests.test_agent_guangya_offline_effects import cloud_backend as cloud_backend  # noqa: PLC0414 - 复用离线 fixture。
from tests.test_config_empty_values_api import login
from tests.test_magnet_recognition import _cloud_archive

OWNER = "tg:v1:777\x1f999|thread=13"
API = "/api/downloads/magnets/"


def link(i: int) -> str:
    return f"magnet:?xt=urn:btih:{i:040x}&tr=https://tracker.invalid/private-passkey"


def selected(i=1):
    return {"id": i, "file_indexes": [0]}


def count():
    with db.get_conn() as conn:
        return conn.execute("SELECT count(*) FROM download_requests").fetchone()[0]


@pytest.fixture
def archive_batch(cloud_backend):
    alternate = "牧神记.2024.S01E113.1080p"
    archived = "牧神记.2024.S01E114.1080p"
    missing = "牧神记.2024.S01E115.1080p"
    _cloud_archive(archived + ".mkv")
    manifests = {
        link(1): {0: "牧神记.2024.S01E113.2160p.mkv"},
        link(2): {0: alternate + ".mkv", 7: alternate + ".chs.ass"},
        link(3): {0: archived + ".mkv"},
        link(4): {0: "牧神记.2024.S01E116.1080p.mkv"},
        link(5): {
            0: archived + ".mkv", 1: missing + ".mkv", 4: archived + ".chs.ass",
            7: missing + ".en.ass", 9: missing + ".cht.srt", 12: "补充.srt",
        },
        link(6): {0: archived + ".mkv", 1: "牧神记.2024.S01E117.1080p.mkv"},
    }

    def resolve(url):
        response = deepcopy(cloud_backend.manifest)
        files = [
            {"fileIndex": index, "name": name, "path": "/" + name, "type": "file",
             "size": 600_000_000 if name.endswith(".mkv") else 5_000}
            for index, name in manifests[url].items()
        ]
        response["data"].update(subfiles=files, excludeIndices=[], totalSize=sum(file["size"] for file in files))
        return response

    cloud_backend.transport.cloud_resolve_url.side_effect = resolve
    return "\n".join(manifests)


def test_web_paste_without_names_and_explicit_multiselect(cloud_backend):
    text = "\n".join(link(i + 1) for i in range(12))
    app = create_app()
    with TestClient(app) as client, TestClient(app) as other:
        headers = login(client)
        other_headers = login(other)

        def post(action, **body):
            return client.post(API + action, headers=headers, json=body)

        assert client.post(API + "preview", json={"text": text}).status_code == 403
        data = post("preview", text=text, automatic=True).json()
        assert data["total"] == 12 and len(data["items"]) == 12
        assert all([f["index"] for f in row["files"] if f["selected"]] == [0] for row in data["items"])
        assert "magnet:" not in json.dumps(data) and "private-passkey" not in json.dumps(data)
        token = data["token"]
        params = {"token": token, "target": "guangya", "items": [selected(i) for i in range(1, 12)]}
        params["items"].append({"id": 12, "file_indexes": [3, 0]})
        assert other.post(API + "submit", json=params, headers=other_headers).status_code == 400
        assert count() == 0 and not cloud_backend.staging
        result = post("submit", **params).json()
        assert result["submitted"] == 12, result
        assert count() == len(cloud_backend.creates) == 12
        assert [call["fileIndexes"] for call in cloud_backend.creates] == [[0]] * 11 + [[0, 3]]
        assert "private-passkey" not in json.dumps(result)
        assert post("submit", **params).status_code == 400
        assert all(item["disabled"] for item in post("preview", text=text).json()["items"])
        assert len(cloud_backend.creates) == 12


def test_source_pages_duplicates_queries_and_append_cancel(cloud_backend):
    for user in ("这些是什么？", "先别下载，帮我看看", "不要提交", "只查下载状态"):
        assert batch.preview(user + "\n" + link(7), automatic=True, owner=OWNER) == {"chat": True}
    assert not cloud_backend.transport.cloud_resolve_url.called
    body = f"【第一集】\nhttps://publisher.invalid/1?from=abc\n{link(7)}\n{link(7).split('&')[0]}\nmagnet:?xt=bad"
    data = batch.preview(body, owner=OWNER, automatic=True)
    assert (data["total"], data["duplicates"], data["invalid"]) == (1, 1, 1)
    data2 = batch.preview(link(8), owner=OWNER, append_to=data["token"])
    assert data2["total"] == 2 and data2["duplicates"] == 1
    with pytest.raises(ValueError):
        batch.cancel(data["token"], owner=OWNER)
    assert batch.cancel(data2["token"], owner=OWNER)["cancelled"]
    with pytest.raises(ValueError):
        batch.submit(data2["token"], owner=OWNER, target="guangya", items=[selected()])
    assert not cloud_backend.staging and not count()


def test_release_title_with_question_does_not_override_user_download_instruction(cloud_backend):
    body = f"【为什么周日总是下雨？】第 1–2 集\n来源：https://publisher.invalid/album\n{link(7)}\n{link(8)}\n{link(7)}"
    for user in ("请先只查进度，不要下载", "这两条有什么区别？", "取消这两条下载"):
        assert batch.preview(user + "\n" + body, owner=OWNER, automatic=True) == {"chat": True}
    assert not cloud_backend.transport.cloud_resolve_url.called
    result = batch.preview("请把这两条下载到光鸭\n" + body, owner=OWNER, automatic=True)
    assert (result["total"], result["duplicates"]) == (2, 1)
    assert count() == 0 and not cloud_backend.creates


def test_reject_invalid_choices_before_any_admission(cloud_backend):
    data = batch.preview(link(1) + "\n" + link(2), owner=OWNER)
    data["items"][1]["files"][2]["locked"] = False
    for bad in ({"id": 2, "whole": True}, selected(True), selected(), selected(3),
                *({"id": 2, "file_indexes": x} for x in ([2], [999], [True], [0, 0], [], None))):
        with pytest.raises(ValueError):
            batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected(), bad])
    with pytest.raises(ValueError):
        batch.submit(data["token"], owner=OWNER, target="guangya", nsfw_source_id="unlisted", items=[selected()])
    cloud_backend.credential_generation += 1
    with pytest.raises(ValueError, match="登录"):
        batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected()])
    cloud_backend.credential_generation -= 1
    config.set_and_save({"QB_URL": "http://qb.invalid"})
    with pytest.raises(ValueError, match="配置"):
        batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected()])
    assert count() == 0 and not cloud_backend.staging


def test_two_previews_completion_and_late_confirm(cloud_backend):
    tokens = [batch.preview(link(1), owner=OWNER)["token"] for _ in range(2)]

    def confirm(token):
        return batch.submit(token, owner=OWNER, target="guangya", items=[selected()])

    result = confirm(tokens[0])
    row = repo.get_download_request(result["items"][0]["request_id"])
    assert row is not None
    assert row["origin"] == "telegram" and row["user_id"] == "999" and row["chat_id"] == "777"
    repo.update_download_request(row["id"], status="completed", gy_status="completed")
    assert confirm(tokens[1])["skipped"] == 1
    assert count() == len(cloud_backend.creates) == 1
    assert batch.preview(link(1), owner=OWNER)["items"][0]["disabled"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots = [batch.preview(link(2), owner=OWNER) for _ in range(2)]
        receipts = list(pool.map(confirm, [s["token"] for s in snapshots]))
    assert sorted(r["submitted"] for r in receipts) == [0, 1]
    assert count() == len(cloud_backend.creates) == 2


def test_changed_manifest_before_submission_and_safe_retry(cloud_backend):
    data = batch.preview(link(1), owner=OWNER)
    cloud_backend.manifest["data"]["subfiles"][0]["name"] = "Changed.S01E02.mp4"
    result = batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected()])
    assert result["failed"] == 1 and result["items"][0]["retryable"]
    assert not cloud_backend.creates and not cloud_backend.staging
    updated = batch.preview(link(1), owner=OWNER)
    assert not updated["items"][0]["disabled"]
    assert batch.submit(updated["token"], owner=OWNER, target="guangya", items=[selected()])["submitted"] == 1


def test_unavailable_file_list_qb_requires_explicit_whole(cloud_backend, monkeypatch):
    config.set_and_save({"QB_URL": "http://qb.invalid"})
    cloud_backend.transport.cloud_resolve_url.side_effect = ValueError("private-passkey")
    data = batch.preview(link(1), owner=OWNER)
    assert data["items"][0]["resolve_error"] and not data["items"][0]["selected"]
    assert "private-passkey" not in json.dumps(data)
    token = data["token"]
    for target, choice in (("qb", selected()), ("guangya", {"id": 1, "whole": True}),
                           ("both", {"id": 1, "whole": True})):
        with pytest.raises(ValueError):
            batch.submit(token, owner=OWNER, target=target, items=[choice])
    assert count() == 0
    monkeypatch.setattr(downloads, "dispatch_request", lambda *a, **kw: {"succeeded": ["qb"]})
    result = batch.submit(token, owner=OWNER, target="qb", items=[{"id": 1, "whole": True}])
    assert result["submitted"] == 1


def test_distinct_destinations_and_partial_receipts(cloud_backend, monkeypatch):
    cloud_backend.rules = replace(cloud_backend.rules, secondary_enabled=True, secondary_dir_id="side",
                                  secondary_dir_name="其它", secondary_keywords=("side",))
    data = batch.preview(link(1) + "\n" + link(2) + "&dn=side", owner=OWNER)
    assert [item["directory"] for item in data["items"]] == ["接收目录", "其它"]
    destinations = []

    def dispatch(request_id, target, **kwargs):
        destinations.append(kwargs["gy_target_dir"])
        if len(destinations) == 1:
            raise TimeoutError("private-passkey")
        return {"succeeded": ["guangya"]}

    monkeypatch.setattr(downloads, "dispatch_request", dispatch)
    result = batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected(), selected(2)])
    assert destinations == ["receive", "side"]
    assert [r["status"] for r in result["items"]] == ["manual_review", "submitted"]
    assert not any(r["retryable"] for r in result["items"])
    assert "private-passkey" not in json.dumps(result)


@pytest.mark.parametrize("include_qb", [True, False])
def test_dual_target_file_selection_never_falls_back_to_whole(cloud_backend, monkeypatch, include_qb):
    import requests

    from tests.test_qb_file_selection import MAGNET, QBServer

    server = QBServer()
    if not include_qb:
        server.version = "2.11.8"
    config.set_and_save({"QB_URL": "http://qb.invalid", "QB_API_KEY": "fixture-token"})
    monkeypatch.setattr(requests.Session, "request", lambda _session, *a, **kw: server.request(*a, **kw))
    data = batch.preview(MAGNET, owner=OWNER)
    assert not server.mutations and not cloud_backend.creates
    receipt = batch.submit(data["token"], owner=OWNER, target="both", items=[selected()])["items"][0]
    assert receipt["status"] == ("submitted" if include_qb else "partial")
    assert not receipt["retryable"]
    assert server.mutations == (["add", "prioritize", "start"] if include_qb else [])
    assert [call["fileIndexes"] for call in cloud_backend.creates] == [[0]]
    assert batch.preview(MAGNET, owner=OWNER)["items"][0]["disabled"]


def test_ambiguous_backend_blocks_replacement_even_for_failed_root(cloud_backend):
    cloud_backend.reject_create = True
    data = batch.preview(link(2), owner=OWNER)
    failed = batch.submit(data["token"], owner=OWNER, target="guangya", items=[selected()])
    assert failed["failed"] == 1
    retry = batch.preview(link(2), owner=OWNER)
    request_id = failed["items"][0]["request_id"]
    repo.update_download_request(request_id, status="failed", gy_status="manual_review")
    assert batch.submit(retry["token"], owner=OWNER, target="guangya", items=[selected()])["skipped"] == 1
    assert batch.preview(link(2), owner=OWNER)["items"][0]["disabled"]
    assert len(cloud_backend.creates) == count() == 1


def test_qb_does_not_match_a_different_file_with_the_same_display_name(cloud_backend, monkeypatch):
    import requests

    from tests.test_qb_file_selection import MAGNET, VIDEO_SIZE, QBServer

    server = QBServer()
    config.set_and_save({"QB_URL": "http://qb.invalid", "QB_API_KEY": "fixture-token"})
    monkeypatch.setattr(requests.Session, "request", lambda _session, *a, **kw: server.request(*a, **kw))
    original = "夜航  S01E01.mkv"
    display = "夜航 S01E01.mkv"
    cloud_backend.manifest["data"]["subfiles"][0].update(name=original, path="/" + original)
    for file in server.files:
        if file["index"] == 2:
            file["name"] = f"Release/{original}"
        elif file["index"] == 0:
            file.update(name=f"Release/{display}", size=VIDEO_SIZE)
    data = batch.preview(MAGNET, owner=OWNER)
    assert data["items"][0]["files"][0]["name"] == display
    assert original not in json.dumps(data, ensure_ascii=False)
    result = batch.submit(data["token"], owner=OWNER, target="qb", items=[selected()])
    assert result["submitted"] == 1
    assert server.task is not None
    assert [f["index"] for f in server.task["files"] if f["priority"]] == [2]
