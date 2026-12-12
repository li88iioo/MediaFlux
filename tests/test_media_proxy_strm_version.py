"""STRM version observations through the two real playback HTTP entry points."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from typing import cast
from unittest.mock import patch

import httpx
import pytest

from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import media_proxy, strm
from app.routes import proxy
from tests import test_playgy_quality as quality
from tests.support import isolated_test_database
from tests.test_strm_hardening import _TreeClient


@pytest.fixture
def playback(monkeypatch):
    fixture = quality.PlayGyQualityTests()
    try:
        fixture.setUp()
        monkeypatch.setattr(media_proxy, "playgy_signed_urls", proxy._playgy_signed_urls)
        yield fixture
    finally:
        fixture.doCleanups()


def _version_pointer(etag, size):
    return strm.build_play_url("http://testserver", quality._FILE_ID, etag, size, quality._FILENAME)


def _observe_replacement():
    strm._observe_playgy_version(
        GuangYaFile(quality._FILE_ID, quality._FILENAME, False, 40, "v2", "source"),
        {"etag": "v1", "size": 20},
    )


def test_playgy_discards_in_flight_old_link_and_reuses_replacement(playback):
    old = _version_pointer("v1", 20)
    begun, release = Event(), Event()
    original = playback.provider.original_url
    replacement = "https://storage.invalid/replacement.mp4"
    fetches = []

    def request(path, method="GET", **kwargs):
        assert path == quality._ORIGINAL_URL
        payload = deepcopy(playback.provider.original_response)
        fetches.append(payload["data"]["signedURL"])
        if len(fetches) == 1:
            begun.set()
            assert release.wait(3)
        return httpx.Response(200, json=payload, request=httpx.Request(method, path))

    with patch.object(playback.provider, "request", side_effect=request), ThreadPoolExecutor(1) as pool:
        pending = pool.submit(playback.http.get, old)
        try:
            assert begun.wait(3)
            playback.provider.original_response["data"]["signedURL"] = replacement
            _observe_replacement()
        finally:
            release.set()
        response = pending.result(timeout=4)
        assert (response.status_code, response.headers.get("location")) == (302, replacement)
        for pointer in (old, _version_pointer("v2", 40)):
            cached = playback.http.get(pointer)
            assert (cached.status_code, cached.headers.get("location")) == (302, replacement)
        assert fetches == [original, replacement]


@pytest.mark.parametrize("prefix", ["", "/emby"], ids=["jellyfin", "emby"])
def test_late_head_preserves_replacement_after_new_proxy_stream_is_played(playback, tmp_path, monkeypatch, prefix):
    monkeypatch.setattr(proxy, "_PLAYGY_HEAD_VERSION_TIMEOUT", 6.0)
    source = "source"
    older = GuangYaFile(quality._FILE_ID, quality._FILENAME, False, 20, "v1", source)
    newer = GuangYaFile(quality._FILE_ID, quality._FILENAME, False, 40, "v2", source)
    cloud = _TreeClient({source: [older]})
    pointer = tmp_path / strm.STRM_SUBDIR / (quality._FILENAME.removesuffix(".mp4") + ".strm")
    replacement = "https://storage.invalid/replacement.mp4"
    token = "fixture-media-client"
    headers = {"X-Emby-Token": token}
    begun, release = Event(), Event()
    info = playback.provider.detail["data"]["fileInfo"]
    info.update(etag="v1", fileSize=20)
    original_request = playback.provider.request

    def request(path, method="GET", **kwargs):
        if path == quality._DETAIL and not begun.is_set():
            snapshot = original_request(path, method, **kwargs)
            begun.set()
            assert release.wait(5)
            return snapshot
        return original_request(path, method, **kwargs)

    def sync():
        return strm.sync_strm(source, "http://testserver", str(tmp_path), client=cast(GuangYaClient, cloud))

    with isolated_test_database(), playback._proxy_http(lambda: pointer.read_text().strip()) as (http, upstream, authorized):
        authorized.return_value = True

        def negotiate():
            response = http.post(prefix + "/Items/quality-item/PlaybackInfo", params={"api_key": token}, json={})
            assert response.status_code == 200
            return response.json()["MediaSources"][0]["DirectStreamUrl"]

        assert sync()["generated"] == 1
        old = negotiate()
        baseline = http.get(old, headers=headers)
        assert (baseline.status_code, baseline.headers.get("location")) == (302, playback.provider.original_url)
        assert playback._calls() == [quality._ORIGINAL_URL]
        with patch.object(playback.provider, "request", side_effect=request), ThreadPoolExecutor(1) as pool:
            head = pool.submit(playback.http.head, pointer.read_text().strip(), headers={"Range": "bytes=0-3"})
            try:
                assert begun.wait(2)
                cloud.tree[source] = [newer]
                info.update(etag="v2", fileSize=40)
                playback.provider.original_response["data"]["signedURL"] = replacement
                assert sync()["updated"] == 1
                assert pointer.read_text().strip() == _version_pointer("v2", 40)
                assert http.get(old, headers=headers).status_code == 409
                fresh = negotiate()
                response = http.get(fresh, headers=headers)
                assert (response.status_code, response.headers.get("location")) == (302, replacement)
            finally:
                release.set()
            late = head.result(timeout=3)

        stale = http.get(old, headers=headers)
        assert stale.status_code == 409
        assert stale.json() == {"error": "播放源已变化，请重新协商"}
        assert "location" not in stale.headers
        assert (late.status_code, late.headers.get("location")) == (307, replacement)
        assert "content-range" not in late.headers and "etag" not in late.headers
        for stream in (fresh, negotiate()):
            response = http.get(stream, headers=headers)
            assert (response.status_code, response.headers.get("location")) == (302, replacement)
        assert len(upstream) == 3
        current = playback.http.head(pointer.read_text().strip(), headers={"Range": "bytes=25-25"})
        assert (current.status_code, current.headers.get("content-range")) == (206, "bytes 25-25/40")
