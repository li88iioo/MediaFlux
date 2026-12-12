"""同一签名 STRM 的云端画质合同：真实路由、客户端与隔离 Provider。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, time
from typing import Any, cast
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import ASGIApp
from uvicorn._types import ASGI3Application
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.clients import guangya as guangya_module
from app.clients.guangya import GuangYaClient
from app.modules.playgy_signing import sign_playgy
from app.modules import media_proxy
from app.modules.strm import build_play_url
from app.routes import proxy


_FILE_ID = "quality-file"
_ETAG = "quality-etag"
_SIZE = 8_765_432_100
_FILENAME = "裁切影片.mp4"
_SOURCE_GCID = "source-gcid"
_MP4_GCID = "same-size-h264"
_AV1_GCID = "same-size-av1"
_HLS_GCID = "cropped-hls"
_FORMAT_FAMILY = "mov,mp4,m4a,3gp,3g2,mj2"
_API = "https://api.guangyapan.com/"
_DETAIL = _API + "userres/v1/file/get_file_detail"
_ORIGINAL_URL = _API + "nd.bizuserres.s/v1/get_res_download_url"
_VOD_URL = _API + "userres/v1/file/get_vod_download_url"
_ACCESS_TOKEN = "quality-test-access-token-never-real"
_REFRESH_TOKEN = "quality-test-refresh-token-never-real"
_PRIVATE_DETAIL = "private-provider-diagnostic"
_PRIVATE_BASE = "http://192.168.1.12:1258"
_PUBLIC_BASE = "https://mf.example:8443"
_VARIANT_FIELDS = {
    "id", "original", "label", "width", "height", "video_codec",
    "audio_codec", "bitrate", "duration", "transport", "mime_type", "container",
}


def _resource(gcid, width=3840, height=1608, *, video_type="mp4", codec="h264"):
    return {"gcid": gcid, "info": {
        "resolution": {"width": width, "height": height},
        "duration": 7200, "bitRate": 6_000_000,
        "videoCodec": codec, "audioCodec": "aac", "videoType": video_type,
        "resolutionName": f"{width}×{height}", "needVipType": 0,
    }}


class _Provider:
    """只允许详情与取流三个只读接口；意外转码请求也会被记录并拒绝。"""

    token = _ACCESS_TOKEN
    refresh_token_value = _REFRESH_TOKEN
    token_expires_at = None
    download_url_user_agent_bound = False

    def __init__(self):
        source = _resource(_SOURCE_GCID, video_type=_FORMAT_FAMILY, codec="hevc")
        source["info"]["mimeType"] = "video/mp4"
        self.detail: dict[str, Any] = {"code": 0, "msg": "success", "data": {
            "fileInfo": {"fileId": _FILE_ID, "gcid": _SOURCE_GCID,
                         "fileName": _FILENAME, "fileSize": _SIZE},
            "videoResource": [
                source, _resource(_MP4_GCID), _resource(_AV1_GCID, codec="av1"),
                _resource(_HLS_GCID, 1920, 804, video_type="mpegts"),
            ],
        }}
        self.original_url = "https://storage.invalid/original.mp4?signature=original-test"
        self.original_response: dict[str, Any] = {"code": 0, "msg": "success", "data": {
            "signedURL": self.original_url, "urlDuration": 21600,
        }}
        self.vod_responses: dict[str, dict[str, Any]] = {
            gcid: {"code": 0, "msg": "success", "data": {
                "signedURL": f"https://storage.invalid/{gcid}.{extension}?signature=vod-test",
                "urlDuration": 600,
            }}
            for gcid, extension in ((_MP4_GCID, "mp4"), (_AV1_GCID, "mp4"), (_HLS_GCID, "m3u8"))
        }
        self.calls = []
        self.on_request = None

    def request(self, url, method="GET", **kwargs):
        call = {"url": url, "method": method, "json": deepcopy(kwargs.get("json")),
                "timeout": kwargs.get("timeout")}
        self.calls.append(call)
        if self.on_request is not None:
            self.on_request(call)
        if method != "POST":
            raise AssertionError(f"画质读取必须使用 POST: {method}")
        if url == _DETAIL:
            payload = self.detail
        elif url == _ORIGINAL_URL:
            payload = self.original_response
        elif url == _VOD_URL:
            payload = self.vod_responses[kwargs["json"]["gcid"]]
        else:
            raise AssertionError(f"禁止请求转码或其它接口: {url}")
        return httpx.Response(200, json=deepcopy(payload), request=httpx.Request(method, url))


class PlayGyQualityTests(unittest.TestCase):
    def setUp(self):
        # 此处只挂载播放路由，不借用其它应用 lifespan 启停的进程池。
        runtime = media_proxy._SignedMediaProbeExecutorRuntime()
        self.enterContext(patch.object(media_proxy, "_signed_media_probe_runtime", runtime))
        self.addCleanup(runtime.shutdown)
        self.provider = _Provider()
        self.client = object.__new__(GuangYaClient)
        self.client._raw = self.provider
        self.client._last_persisted_token = _ACCESS_TOKEN
        self.clock = [1000.0]
        self.enterContext(patch.object(self.client, "_invalidate_if_stale", return_value=False))
        self.enterContext(patch.dict(guangya_module._READ_CONGESTION, {}, clear=True))
        self.enterContext(patch.object(guangya_module, "monotonic", side_effect=lambda: self.clock[0]))
        self.enterContext(patch.object(guangya_module, "sleep", side_effect=self._advance))
        self.factory = self.enterContext(patch.object(media_proxy, "GuangYaClient", return_value=self.client))
        self.enterContext(patch.object(media_proxy, "close_guangya_client"))
        self.enterContext(patch.object(proxy, "GuangYaClient", return_value=self.client))
        self.enterContext(patch.object(proxy, "close_guangya_client"))
        self.enterContext(patch.object(proxy, "_playgy_signed_urls", media_proxy.SignedUrlCache(max_entries=16)))
        self.enterContext(patch("app.modules.playgy_signing.get_web_secret", return_value="quality-tests-isolated-signing-key"))
        app = FastAPI()
        app.include_router(proxy.router)
        self.http = self.enterContext(TestClient(app, follow_redirects=False))
        self.strm_url = build_play_url("http://testserver", _FILE_ID, _ETAG, _SIZE, _FILENAME)

    def _advance(self, seconds):
        self.clock[0] += seconds

    def _url(self, *, base=None, **query):
        return (base or self.strm_url) + "&" + urlencode(query)

    def _calls(self):
        return [call["url"] for call in self.provider.calls]

    def test_original_link_distinguishes_upstream_outage_from_missing_and_recovers(self):
        original_payload = self.provider.original_response
        for failure in ("503", "network", "provider-rate-limit"):
            with self.subTest(failure=failure):
                proxy._playgy_signed_urls.clear()
                self.provider.calls.clear()

                def fail_original(call):
                    if call["url"] != _ORIGINAL_URL:
                        return
                    request = httpx.Request("POST", _ORIGINAL_URL)
                    if failure == "503":
                        httpx.Response(503, request=request).raise_for_status()
                    if failure == "network":
                        raise httpx.ConnectError(_PRIVATE_DETAIL, request=request)

                if failure == "provider-rate-limit":
                    self.provider.original_response = {"code": 429, "msg": _PRIVATE_DETAIL, "data": {}}
                self.provider.on_request = fail_original
                try:
                    outage = self.http.get(self.strm_url)
                    self.assertEqual(outage.status_code, 503)
                    self.assertNotIn(_PRIVATE_DETAIL, outage.text)
                    self.assertGreaterEqual(self._calls().count(_ORIGINAL_URL), 2)

                    deadline = monotonic() + media_proxy.PLAYGY_SIGNED_URL_TIMEOUT_SECONDS
                    shared = media_proxy.run_signed_media_probe_sync(
                        lambda: media_proxy.resolve_guangya_playback(
                            _FILE_ID, cache=media_proxy.SignedUrlCache(), deadline=deadline,
                        ),
                        deadline=deadline,
                    )
                    self.assertIsInstance(shared, media_proxy.SignedUrlCacheResult)
                    self.assertIsNone(shared.url)
                finally:
                    self.provider.on_request = None

                self.provider.original_response = {"code": 0, "msg": "success", "data": {}}
                missing = self.http.get(self.strm_url)
                self.assertEqual((missing.status_code, missing.json()), (404, {"error": "无法获取直链"}))
                self.provider.original_response = original_payload
                recovered = self.http.get(self.strm_url)
                self.assertEqual((recovered.status_code, recovered.headers["location"]),
                                 (302, self.provider.original_url))

    @contextmanager
    def _proxy_http(
        self, source_url=None, *, binding=None, enabled=1, forwarded_https=False, cdn=None,
        upstream_session="", playback_info=None,
    ):
        upstream_requests = []
        payload: dict[str, Any] = {"MediaSources": [
            {"Id": "cloud", "Protocol": "Http", "Path": source_url or build_play_url(
                _PRIVATE_BASE, _FILE_ID, _ETAG, _SIZE, _FILENAME,
            )},
            {"Id": "local", "Protocol": "File", "Path": "/media/local.mp4"},
        ]}
        if upstream_session:
            payload["PlaySessionId"] = upstream_session

        async def upstream(request):
            if cdn is not None and request.url.host == "storage.invalid":
                return cdn(request)
            upstream_requests.append(request)
            # 只允许读取 PlaybackInfo；访问旧内网入口或 JF 转码都会失败。
            self.assertEqual((request.method, request.url.host, request.url.port),
                             ("POST", "127.0.0.1", 8096))
            self.assertIn(request.url.path, (
                "/Items/quality-item/PlaybackInfo", "/emby/Items/quality-item/PlaybackInfo",
            ))
            current = deepcopy(payload)
            if callable(source_url):
                current["MediaSources"][0]["Path"] = source_url()
            if playback_info is not None:
                return await playback_info(current)
            return httpx.Response(200, json=current)

        async_client = httpx.AsyncClient
        with ExitStack() as stack:
            stack.enter_context(patch("app.repositories.media_proxy.get_media_proxy_instance", return_value={
                "id": 7, "enabled": enabled, "upstream_url": "http://127.0.0.1:8096", "local_root": "",
            }))
            stack.enter_context(patch("app.repositories.media_proxy.get_media_proxy_binding",
                side_effect=lambda _instance, _item, sources, **_: binding if "cloud" in sources else None))
            stack.enter_context(patch.object(media_proxy.httpx, "AsyncClient", side_effect=lambda **kwargs:
                async_client(transport=httpx.MockTransport(upstream), **kwargs)))
            if cdn is not None:
                stack.enter_context(patch.object(
                    media_proxy, "_pin_signed_media_target", side_effect=lambda url: media_proxy._PinnedUpstreamTarget(
                        url, url, "storage.invalid", "storage.invalid", ("storage.invalid",),
                    ),
                ))
            stack.enter_context(patch.object(media_proxy, "GuangYaClient", return_value=self.client))
            stack.enter_context(patch.object(media_proxy, "close_guangya_client"))
            authorized = stack.enter_context(patch.object(media_proxy, "_client_is_authorized",
                new=AsyncMock(return_value=False)))
            self.proxy_records = []
            def write_playback_record(payload) -> int:
                self.proxy_records.append(dict(payload))
                return len(self.proxy_records)

            recorder = media_proxy.PlaybackRecordWriter(write_record=write_playback_record)
            app = media_proxy.create_proxy_app(
                {
                    "id": 7,
                    "enabled": enabled,
                    "upstream_url": "http://127.0.0.1:8096",
                    "local_root": "",
                },
                playback_record_writer=recorder,
            )
            if forwarded_https:
                app = ProxyHeadersMiddleware(cast(ASGI3Application, app), trusted_hosts=["127.0.0.1"])
            http = stack.enter_context(TestClient(
                cast(ASGIApp, app), base_url=_PUBLIC_BASE.replace("https://", "http://") if forwarded_https else _PUBLIC_BASE,
                headers={"X-Forwarded-Proto": "https"} if forwarded_https else None,
                client=("127.0.0.1", 50000), follow_redirects=False,
            ))
            yield http, upstream_requests, authorized

    def _variants(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue({"protocol", "variants"}.issubset(payload))
        self.assertEqual(payload["protocol"], "mediaflux.playback.v1")
        for variant in payload["variants"]:
            self.assertTrue(_VARIANT_FIELDS.issubset(variant))
            self.assertIsInstance(variant["original"], bool)
            self.assertIsInstance(variant["label"], str)
            self.assertTrue(variant["label"])
        variants = {variant["id"]: variant for variant in payload["variants"]}
        self.assertEqual(len(variants), len(payload["variants"]))
        return variants

    def _resolved(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue({"protocol", "variant", "url", "expires_in"}.issubset(payload))
        self.assertEqual(payload["protocol"], "mediaflux.playback.v1")
        self.assertTrue(_VARIANT_FIELDS.issubset(payload["variant"]))
        return payload

    def _error(self, response, status):
        self.assertEqual(response.status_code, status, response.text)
        self.assertIsInstance(response.json().get("error"), str)
        public = response.text + str(dict(response.headers))
        for private in (_ACCESS_TOKEN, _REFRESH_TOKEN, _PRIVATE_DETAIL,
                        "Traceback", "AttributeError", "RuntimeError", "FileNotFoundError"):
            self.assertNotIn(private, public)

    def test_proxy_source_keeps_quality_entry_and_resolves_original_and_cloud_variant(self):
        for prefix, file_id, etag, forwarded_https in (
            ("", _FILE_ID, _ETAG, False),
            ("/emby", "目录/文件-id", "etag/片段", False),
            ("/emby", "目录/文件-id", "etag/片段", True),
        ):
            for manual_binding in (False, True):
                with self.subTest(prefix=prefix, binding=manual_binding, forwarded_https=forwarded_https):
                    strm_url = build_play_url(_PRIVATE_BASE + prefix, file_id, etag, _SIZE, _FILENAME)
                    original = urlsplit(strm_url)
                    self.provider.detail["data"]["fileInfo"]["fileId"] = file_id
                    self.provider.calls.clear()
                    binding = ({"id": 1, "source_type": "guangya", "guangya_file_id": file_id,
                                "media_source_id": "cloud"} if manual_binding else None)
                    with self._proxy_http(strm_url, binding=binding, forwarded_https=forwarded_https) as (
                        http, upstream, authorized,
                    ):
                        response = http.post(prefix + "/Items/quality-item/PlaybackInfo",
                                             params={"api_key": "quality-client-token"}, json={})
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.request.url.scheme, "http" if forwarded_https else "https")
                        sources = response.json()["MediaSources"]
                        self.assertEqual(sources[1], {
                            "Id": "local", "Protocol": "File", "Path": "/media/local.mp4",
                        })
                        source = sources[0]
                        self.assertEqual(urlsplit(source["Path"]).path, prefix + "/Videos/quality-item/stream")
                        self.assertEqual(parse_qs(urlsplit(source["Path"]).query)["MediaSourceId"], ["cloud"])
                        self.assertEqual(source["Protocol"], "File")
                        entry = source["MediaFluxPlayback"]
                        self.assertEqual(entry, {"protocol": "mediaflux.playback.v1",
                            "source_url": _PUBLIC_BASE + original.path + "?" + original.query})
                        if prefix:
                            self.assertEqual(parse_qs(original.query)["enc"], ["b64"])

                        # 离开内网后的匿名请求只持有签名入口，无 JF token 或播放 capability。
                        http.cookies.clear()
                        variants = self._variants(http.get(self._url(base=entry["source_url"], view="variants")))
                        self.assertEqual(set(variants), {"original", _MP4_GCID, _AV1_GCID, _HLS_GCID})
                        for quality in ("original", _HLS_GCID):
                            resolved = self._resolved(http.get(self._url(
                                base=entry["source_url"], view="resolve", quality=quality,
                            )))
                            expected = (self.provider.original_response if quality == "original"
                                        else self.provider.vod_responses[quality])["data"]
                            self.assertEqual(resolved["variant"], variants[quality])
                            self.assertEqual(resolved["url"], expected["signedURL"])
                            self.assertEqual(resolved["expires_in"], expected["urlDuration"])
                        self.assertEqual(len(upstream), 1)
                        authorized.assert_not_awaited()
                    self.assertEqual(self._calls(), [_DETAIL, _DETAIL, _ORIGINAL_URL, _DETAIL, _VOD_URL])
                    self.assertTrue(all(call["json"]["fileId"] == file_id for call in self.provider.calls))
                    self.assertEqual(self.provider.calls[-1]["json"], {"fileId": file_id, "gcid": _HLS_GCID})

    def test_proxy_quality_rejects_bad_signatures_parameters_and_head_before_network(self):
        base = urlsplit(build_play_url(_PUBLIC_BASE + "/emby", "目录/文件-id", "etag/片段", _SIZE, _FILENAME))
        signed = {key: values[0] for key, values in parse_qs(base.query).items()}
        cases = (
            ("GET", {"sig": None, "view": "variants"}, 403),
            ("GET", {"sig": "0" * 64, "view": "resolve", "quality": _HLS_GCID}, 403),
            ("GET", {"v": "2", "view": "variants"}, 403),
            ("GET", {"sig": "0" * 64, "view": "unknown"}, 403),
            ("GET", {"enc": "unknown", "view": "variants"}, 400),
            ("GET", {"view": "unknown"}, 400),
            ("GET", {"view": "resolve"}, 400),
            ("GET", {"view": "resolve", "quality": ""}, 400),
            ("GET", {"view": "variants", "quality": "original"}, 400),
            ("GET", {"quality": "original"}, 400),
            ("HEAD", {"view": "variants"}, 405),
            ("HEAD", {"view": "resolve", "quality": _HLS_GCID}, 405),
        )
        with self._proxy_http() as (http, upstream, authorized):
            for method, updates, status in cases:
                with self.subTest(method=method, query=updates):
                    query = {key: value for key, value in {**signed, **updates}.items() if value is not None}
                    response = http.request(method, base.path, params=query, headers={"Range": "bytes=0-0"})
                    if method == "HEAD":
                        self.assertEqual(response.status_code, status)
                        self.assertEqual(response.headers.get("allow"), "GET")
                        self.assertEqual(response.content, b"")
                    else:
                        self._error(response, status)
                    self.assertNotIn("location", response.headers)
                    self.assertNotIn("content-range", response.headers)
            for path in (base.path.rsplit("/", 1)[0], base.path.rsplit("/", 1)[0].removeprefix("/emby")):
                with self.subTest(path=path):
                    self._error(http.get(path, params={**signed, "view": "variants"}), 404)
            authorized.assert_not_awaited()
            self.assertEqual(upstream, [])
        self.factory.assert_not_called()
        self.assertEqual(self.provider.calls, [])

    def test_quality_json_never_records_a_media_relay_or_cache_miss(self):
        with self._proxy_http() as (http, upstream, authorized):
            response = http.post("/Items/quality-item/PlaybackInfo?api_key=client-token")
            source_url = response.json()["MediaSources"][0]["MediaFluxPlayback"]["source_url"]
            variants = http.get(self._url(base=source_url, view="variants"))
            resolved = http.get(self._url(base=source_url, view="resolve", quality="original"))
            self.assertEqual(variants.status_code, 200)
            self.assertEqual(resolved.status_code, 200)
            authorized.assert_not_awaited()
            self.assertEqual(len(upstream), 1)
        self.assertEqual([row["route_class"] for row in self.proxy_records], ["playback_info"])

    def test_proxy_disabled_instance_rejects_signed_quality_requests_before_network(self):
        base = build_play_url(_PUBLIC_BASE, _FILE_ID, _ETAG, _SIZE, _FILENAME)
        with self._proxy_http(enabled=0) as (http, upstream, authorized):
            for method, query in (("GET", {"view": "variants"}),
                                  ("GET", {"view": "resolve", "quality": "original"}),
                                  ("HEAD", {"view": "variants"})):
                with self.subTest(method=method, query=query):
                    response = http.request(method, self._url(base=base, **query))
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn("location", response.headers)
                    if method == "HEAD":
                        self.assertEqual(response.content, b"")
                    else:
                        self._error(response, 503)
            authorized.assert_not_awaited()
            self.assertEqual(upstream, [])
        self.factory.assert_not_called()
        self.assertEqual(self.provider.calls, [])

    def test_proxy_without_quality_view_keeps_legacy_redirect_authorization(self):
        base = build_play_url(_PUBLIC_BASE, _FILE_ID, _ETAG, _SIZE, _FILENAME)
        with self._proxy_http() as (http, upstream, authorized):
            for method in ("GET", "HEAD"):
                with self.subTest(method=method):
                    response = http.request(method, base)
                    self.assertEqual(response.status_code, 401)
                    self.assertNotIn("location", response.headers)
            self.assertEqual(authorized.await_count, 2)
            self.assertEqual(self.provider.calls, [])
            self.assertEqual(upstream, [])

            response = http.post("/Items/quality-item/PlaybackInfo",
                                 params={"api_key": "quality-client-token"}, json={})
            self.assertEqual(response.status_code, 200, response.text)
            authorized.return_value = True
            redirect = http.get(self._url(base=base, api_key="quality-client-token"))
            self.assertEqual(redirect.status_code, 302, redirect.text)
            self.assertEqual(redirect.headers["location"], self.provider.original_url)
            self.assertEqual(authorized.await_count, 3)
            self.assertEqual(len(upstream), 1)
        self.assertEqual(self._calls(), [_ORIGINAL_URL])

    def test_proxy_original_playback_rekeys_all_routes_on_strm_replacement(self):
        pointer = self.strm_url
        original = self.provider.original_url
        replacement = "https://storage.invalid/replacement.mp4?signature=offline"
        renewed = "https://storage.invalid/renewed.mp4?signature=offline"
        new_size = _SIZE + 42
        reject_replacement = False
        cdn_paths = []

        def cdn(request):
            path = request.url.path
            cdn_paths.append(path)
            if path == "/replacement.mp4" and reject_replacement:
                return httpx.Response(403)
            size, content = (_SIZE, b"a") if path == "/original.mp4" else (new_size, b"b")
            self.assertEqual(request.method, "GET")
            end = int(request.headers["Range"].removeprefix("bytes=0-"))
            return httpx.Response(206, headers={
                "Content-Range": f"bytes 0-{end}/{size}", "Content-Length": str(end + 1),
                "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
            }, stream=httpx.ByteStream(content * (end + 1)))

        def playback_sources(http):
            result = http.post("/Items/quality-item/PlaybackInfo", params={"api_key": token}, json={})
            self.assertEqual(result.status_code, 200, result.text)
            cloud, local = result.json()["MediaSources"]
            self.assertEqual(local["Path"], "/media/local.mp4")
            direct = cloud["MediaFluxPlayback"]["source_url"]
            self.assertEqual(urlsplit(direct).path, urlsplit(pointer).path)
            self.assertEqual(urlsplit(direct).query, urlsplit(pointer).query)
            return self._url(base=direct, api_key=token), cloud["DirectStreamUrl"]

        token = "quality-client-token"
        with self._proxy_http(lambda: pointer, cdn=cdn) as (http, _, authorized):
            authorized.return_value = True
            old_direct, old_stream = playback_sources(http)
            for url in (old_stream, old_direct):
                response = http.get(url, headers={"X-Emby-Token": token})
                self.assertEqual((response.status_code, response.headers.get("location")), (302, original))
            self.assertEqual(self._calls(), [_ORIGINAL_URL])

            pointer = build_play_url("http://testserver", _FILE_ID, "new/版本", new_size, _FILENAME)
            self.assertIn("enc=b64", pointer)
            self.provider.original_response["data"]["signedURL"] = replacement
            self.provider.detail["data"]["fileInfo"].update(etag="new/版本", fileSize=new_size)
            new_direct, new_stream = playback_sources(http)
            stale = http.get(old_stream, headers={"X-Emby-Token": token, "Range": "bytes=0-4"})
            self.assertEqual(stale.status_code, 409, stale.text)
            for url in (new_stream, new_direct):
                with self.subTest(url=urlsplit(url).path):
                    response = http.get(url, headers={"X-Emby-Token": token})
                    self.assertEqual((response.status_code, response.headers.get("location")), (302, replacement))
            self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])

            http_stream = urlunsplit(("http", urlsplit(_PUBLIC_BASE).netloc, *urlsplit(new_stream)[2:]))
            ranged = http.get(http_stream, headers={
                "X-Emby-Token": token, "User-Agent": "Media3 fixture", "Range": "bytes=0-4",
            })
            self.assertEqual((ranged.status_code, ranged.content, ranged.headers["content-range"]),
                             (206, b"bbbbb", f"bytes 0-4/{new_size}"))
            self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])
            self.assertEqual(self.http.get(pointer).headers["location"], replacement)
            self.assertEqual(self.http.head(pointer).headers["content-length"], str(new_size))
            self.assertEqual(self._calls(), [_ORIGINAL_URL] * 3 + [_DETAIL])

            reject_replacement = True
            self.provider.original_response["data"]["signedURL"] = renewed
            head = http.head(new_direct, headers={"X-Emby-Token": token})
            self.assertEqual((head.status_code, head.headers["content-length"]), (200, str(new_size)))
            self.assertEqual(cdn_paths, ["/replacement.mp4", "/replacement.mp4", "/renewed.mp4"])
            self.assertEqual(http.get(new_stream, headers={"X-Emby-Token": token}).headers["location"], renewed)
            self.assertEqual(self._calls(), [_ORIGINAL_URL] * 3 + [_DETAIL, _ORIGINAL_URL])

    def test_negotiated_stream_never_switches_to_another_cloud_file(self):
        pointer = self.strm_url
        replacement_file = "quality-replacement"
        replacement_path = "https://storage.invalid/replacement.mp4?signature=offline"
        requests = []

        def cdn(request):
            requests.append((request.url.path, request.headers["Range"]))
            content = b"aaaaa" if request.url.path == "/original.mp4" else b"bbbbb"
            bounds = request.headers["Range"].removeprefix("bytes=")
            return httpx.Response(206, headers={
                "Content-Range": f"bytes {bounds}/{_SIZE}", "Content-Length": "5",
                "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
            }, stream=httpx.ByteStream(content))

        token = "quality-client-token"
        auth = {"X-Emby-Token": token, "User-Agent": "Media3 fixture"}
        upstream_session = "reused-upstream-session"
        upstream_url = "http://mf.example:8443/Videos/quality-item/stream?" + urlencode({
            "MediaSourceId": "cloud", "PlaySessionId": upstream_session,
        })
        with self._proxy_http(lambda: pointer, cdn=cdn, upstream_session=upstream_session) as (http, _, authorized):
            authorized.return_value = True

            def stream_url():
                response = http.post("/Items/quality-item/PlaybackInfo", params={"api_key": token}, json={})
                self.assertEqual(response.status_code, 200, response.text)
                url = urlsplit(response.json()["MediaSources"][0]["DirectStreamUrl"])
                return urlunsplit(("http", urlsplit(_PUBLIC_BASE).netloc, *url[2:]))

            first_url = stream_url()
            first = http.get(first_url, headers={**auth, "Range": "bytes=0-4"})
            self.assertEqual((first.status_code, first.content), (206, b"aaaaa"))
            alias = http.get(upstream_url, headers={**auth, "Range": "bytes=8-12"})
            self.assertEqual((alias.status_code, alias.content), (206, b"aaaaa"))
            pointer = build_play_url("http://testserver", replacement_file, _ETAG, _SIZE, _FILENAME)
            self.provider.original_response["data"]["signedURL"] = replacement_path
            second_url = stream_url()
            self.assertNotEqual(first_url, second_url)
            old = http.get(first_url, headers={**auth, "Range": "bytes=32-36"})
            self.assertEqual(old.status_code, 409, old.content)
            self.assertEqual(old.json().get("error"), "播放源已变化，请重新协商")
            head = http.head(first_url, headers=auth)
            self.assertEqual(head.status_code, 409)
            self.assertEqual(http.get(upstream_url, headers={**auth, "Range": "bytes=32-36"}).status_code, 409)
            new = http.get(second_url, headers={**auth, "Range": "bytes=32-36"})
            self.assertEqual((new.status_code, new.content), (206, b"bbbbb"))
            self.assertEqual(requests, [
                ("/original.mp4", "bytes=0-4"), ("/original.mp4", "bytes=8-12"),
                ("/replacement.mp4", "bytes=32-36"),
            ])
            self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])

    def test_late_playback_info_keeps_the_already_negotiated_new_source(self):
        pointer = self.strm_url
        old_location = self.provider.original_url
        new_location = "https://storage.invalid/new-source.mp4?signature=offline"
        entered, release = Event(), Event()
        calls = 0

        async def playback_info(payload):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                self.assertTrue(await asyncio.to_thread(release.wait, 8))
            return httpx.Response(200, json=payload)

        auth = {"X-Emby-Token": "quality-client-token"}
        with self._proxy_http(lambda: pointer, playback_info=playback_info) as (http, _, authorized):
            authorized.return_value = True

            def negotiate():
                return http.post("/Items/quality-item/PlaybackInfo", headers=auth, json={})

            original = negotiate().json()["MediaSources"][0]["DirectStreamUrl"]
            self.assertEqual(http.get(original, headers=auth).headers.get("location"), old_location)
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(negotiate)
                try:
                    self.assertTrue(entered.wait(5))
                    pointer = build_play_url("http://testserver", "next-quality-file", _ETAG, _SIZE, _FILENAME)
                    self.provider.original_response["data"]["signedURL"] = new_location
                    latest = negotiate().json()["MediaSources"][0]["DirectStreamUrl"]
                    self.assertEqual(http.get(latest, headers=auth).headers.get("location"), new_location)
                    self.assertEqual(http.get(original, headers=auth).status_code, 409)
                finally:
                    release.set()
                late = pending.result(timeout=5)

            self.assertEqual(http.get(latest, headers=auth).headers.get("location"), new_location)
            self.assertEqual(http.get(original, headers=auth).status_code, 409)
            self.assertEqual(late.status_code, 409, late.text)
            self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])

    def test_known_replacement_rejects_another_viewers_old_version_before_renewal(self):
        binding = {"id": 1, "source_type": "guangya", "guangya_file_id": _FILE_ID, "media_source_id": "cloud"}
        for source_binding in (None, binding):
            with self.subTest(source_binding=bool(source_binding)):
                pointer = self.strm_url
                self.provider.calls.clear()
                self.provider.original_response["data"]["signedURL"] = self.provider.original_url
                cdn_requests = []
                expired = False

                def cdn(request):
                    path = request.url.path
                    bounds = request.headers["Range"].removeprefix("bytes=")
                    cdn_requests.append((path, bounds))
                    if expired and path == "/original.mp4":
                        return httpx.Response(403)
                    content = b"aaaaa" if path == "/original.mp4" else b"bbbbb"
                    return httpx.Response(206, headers={
                        "Content-Range": f"bytes {bounds}/{_SIZE}", "Content-Length": "5",
                        "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
                    }, stream=httpx.ByteStream(content))

                def negotiate(http, token):
                    reply = http.post("/Items/quality-item/PlaybackInfo", headers={"X-Emby-Token": token}, json={})
                    self.assertEqual(reply.status_code, 200, reply.text)
                    url = urlsplit(reply.json()["MediaSources"][0]["DirectStreamUrl"])
                    return urlunsplit(("http", urlsplit(_PUBLIC_BASE).netloc, *url[2:]))

                def seek(http, url, token, start):
                    return http.get(url, headers={"X-Emby-Token": token, "User-Agent": "Media3 fixture",
                                                 "Range": f"bytes={start}-{start + 4}"})

                with self._proxy_http(lambda: pointer, binding=source_binding, cdn=cdn) as (http, _, authorized):
                    authorized.return_value = True
                    old = negotiate(http, "viewer-one")
                    self.assertEqual(seek(http, old, "viewer-one", 0).content, b"aaaaa")
                    pointer = build_play_url("http://testserver", _FILE_ID, "next-version-etag", _SIZE, _FILENAME)
                    self.provider.original_response["data"]["signedURL"] = "https://storage.invalid/replacement.mp4?signature=offline"
                    new = negotiate(http, "viewer-two")
                    self.assertEqual(seek(http, new, "viewer-two", 8).content, b"bbbbb")
                    expired = True
                    stale = seek(http, old, "viewer-one", 16)
                    self.assertEqual(stale.status_code, 409, stale.content)
                    self.assertEqual(stale.json()["error"], "播放源已变化，请重新协商")
                    self.assertEqual(cdn_requests, [("/original.mp4", "0-4"), ("/replacement.mp4", "8-12")])
                    self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])

    def test_proxy_new_verified_version_also_refreshes_legacy_manual_binding(self):
        legacy_pointer = self.strm_url.split("?")[0]
        pointer = legacy_pointer
        legacy_path = "/playgy/" + pointer.split("/playgy/", 1)[1]
        token = "quality-client-token"
        binding = {"id": 1, "source_type": "guangya", "guangya_file_id": _FILE_ID, "media_source_id": "cloud"}
        original = self.provider.original_url
        replacement = "https://storage.invalid/changed.mp4?signature=offline"
        with self._proxy_http(lambda: pointer, binding=binding) as (http, _, authorized):
            authorized.return_value = True
            def stream():
                response = http.post("/Items/quality-item/PlaybackInfo", params={"api_key": token}, json={})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["MediaSources"][0]["DirectStreamUrl"]

            auth = {"X-Emby-Token": token}
            self.assertEqual(http.get(stream(), headers=auth).headers["location"], original)
            self.assertEqual(http.get(legacy_path, headers=auth).headers["location"], original)
            self.assertEqual(self._calls(), [_ORIGINAL_URL])

            signed_pointer = build_play_url("http://testserver", _FILE_ID, "next", _SIZE + 1, _FILENAME)
            pointer = signed_pointer.split("&sig=")[0] + "&sig=" + "0" * 64
            self.provider.original_response["data"]["signedURL"] = replacement
            self.assertEqual(http.get(stream(), headers=auth).headers["location"], original)
            self.assertEqual(self._calls(), [_ORIGINAL_URL])

            pointer = signed_pointer
            self.assertEqual(http.get(stream(), headers=auth).headers["location"], replacement)
            self.assertEqual(http.get(legacy_path, headers=auth).headers["location"], replacement)
            self.assertEqual(self._calls(), [_ORIGINAL_URL] * 2)

            pointer = legacy_pointer
            self.assertEqual(http.get(stream(), headers=auth).headers["location"], replacement)
            self.assertEqual(http.get(legacy_path, headers=auth).headers["location"], replacement)
            self.assertEqual(self._calls(), [_ORIGINAL_URL] * 3)

    def test_proxy_quality_entry_is_only_for_the_bound_file_and_signed_http_source(self):
        cases = [
            (self.strm_url, "another-file"),
            (self.strm_url.split("?")[0], _FILE_ID),
            (self.strm_url.replace("http://testserver", "file://testserver"), _FILE_ID),
            (self.strm_url.replace("http://testserver", "http://user:password@testserver"), _FILE_ID),
            ("/local/movie.mp4", _FILE_ID),
        ]
        for path, file_id in cases:
            with self.subTest(path=path, file_id=file_id):
                payload = {"MediaSources": [{"Id": "cloud", "Path": path,
                           "MediaFluxPlayback": {"protocol": "stale", "source_url": self.strm_url}}]}
                binding = {"id": 1, "source_type": "guangya", "guangya_file_id": file_id,
                           "media_source_id": "cloud"}
                with patch(
                    "app.repositories.media_proxy.get_media_proxy_binding",
                    return_value=binding,
                ):
                    result, changed = media_proxy.rewrite_playback_info(
                        payload,
                        7,
                        "quality-item",
                        upstream_identity="fixture-upstream",
                        dynamic_mappings=media_proxy.DynamicGuangYaMappings(),
                        item_level_scopes=media_proxy.ItemLevelBindingScopes(),
                        playback_grants=media_proxy.PlaybackGrantRegistry(),
                    )
                self.assertTrue(changed)
                self.assertNotIn("MediaFluxPlayback", result["MediaSources"][0])

    def test_variants_preserve_resource_identity_crop_and_real_format_family(self):
        for mime_from_provider in (True, False):
            with self.subTest(mime_from_provider=mime_from_provider):
                self.provider.calls.clear()
                file = self.provider.detail["data"]["fileInfo"]
                file["fileName"] = "影片.bin" if mime_from_provider else _FILENAME
                if not mime_from_provider:
                    self.provider.detail["data"]["videoResource"][0]["info"].pop("mimeType")
                variants = self._variants(self.http.get(self._url(view="variants")))

                self.assertEqual(set(variants), {"original", _MP4_GCID, _AV1_GCID, _HLS_GCID})
                self.assertEqual(sum(row["original"] for row in variants.values()), 1)
                for identity in ("original", _MP4_GCID, _AV1_GCID):
                    self.assertEqual((variants[identity]["width"], variants[identity]["height"]), (3840, 1608))
                original = variants["original"]
                self.assertEqual(original["container"], _FORMAT_FAMILY)
                self.assertEqual((original["transport"], original["mime_type"]), ("file", "video/mp4"))
                cropped = variants[_HLS_GCID]
                self.assertEqual((cropped["width"], cropped["height"]), (1920, 804))
                self.assertEqual((cropped["video_codec"], cropped["audio_codec"]), ("h264", "aac"))
                self.assertEqual((cropped["bitrate"], cropped["duration"]), (6_000_000, 7200))
                self.assertEqual((cropped["transport"], cropped["mime_type"], cropped["container"]),
                                 ("hls", "application/x-mpegURL", "mpegts"))
                self.assertEqual(variants[_AV1_GCID]["video_codec"], "av1")
                self.assertEqual(self._calls(), [_DETAIL])
                self.assertEqual(self.provider.calls[0]["json"], {"fileId": _FILE_ID})

    def test_only_original_keeps_unknown_metadata_and_unknown_expiry_null(self):
        self.provider.detail["data"]["videoResource"] = []
        self.provider.original_response["data"].pop("urlDuration")

        variants = self._variants(self.http.get(self._url(view="variants")))
        resolved = self._resolved(self.http.get(self._url(view="resolve", quality="original")))

        self.assertEqual(set(variants), {"original"})
        original = variants["original"]
        self.assertIs(original["original"], True)
        for field in ("width", "height", "video_codec", "audio_codec", "bitrate", "duration"):
            self.assertIsNone(original[field], field)
        self.assertEqual((original["transport"], original["mime_type"], original["container"]),
                         ("file", "video/mp4", "mp4"))
        self.assertEqual(resolved["variant"], original)
        self.assertIsNone(resolved["expires_in"])
        self.assertEqual(self._calls(), [_DETAIL, _DETAIL, _ORIGINAL_URL])

    def test_cloud_resources_need_real_dimensions_and_their_own_known_video_type(self):
        no_dimensions = _resource("not-generated")
        no_dimensions["info"].pop("resolution")
        no_type = _resource("missing-cloud-format")
        no_type["info"].pop("videoType")
        self.provider.detail["data"]["videoResource"] = [
            _resource(_HLS_GCID, 1920, 804, video_type="mpegts"), no_dimensions,
            _resource("zero-height", height=0), _resource("unknown-format", video_type="unknown"), no_type,
        ]

        variants = self._variants(self.http.get(self._url(view="variants")))

        self.assertEqual(set(variants), {"original", _HLS_GCID})
        self.assertEqual(self._calls(), [_DETAIL])

    def test_resolve_uses_each_resource_url_and_hls_never_uses_original_size(self):
        variants = self._variants(self.http.get(self._url(view="variants")))
        urls = []
        for quality in ("original", _MP4_GCID, _AV1_GCID, _HLS_GCID):
            with self.subTest(quality=quality):
                response = self.http.get(self._url(view="resolve", quality=quality),
                                         headers={"Range": "bytes=0-0"})
                resolved = self._resolved(response)
                original = quality == "original"
                data = (self.provider.original_response if original else self.provider.vod_responses[quality])["data"]
                self.assertEqual(resolved["variant"], variants[quality])
                self.assertEqual(resolved["url"], data["signedURL"])
                self.assertEqual(resolved["expires_in"], 21600 if original else 600)
                self.assertEqual(self.provider.calls[-1]["url"], _ORIGINAL_URL if original else _VOD_URL)
                self.assertEqual(self.provider.calls[-1]["json"],
                                 {"fileId": _FILE_ID} if original else {"fileId": _FILE_ID, "gcid": quality})
                self.assertNotEqual(response.headers.get("content-length"), str(_SIZE))
                self.assertNotIn("content-range", response.headers)
                self.assertNotIn("location", response.headers)
                urls.append(resolved["url"])
        self.assertEqual(len(set(urls)), 4)
        self.assertEqual(self._calls(), [_DETAIL] + [_DETAIL, _ORIGINAL_URL] + [_DETAIL, _VOD_URL] * 3)

    def test_foreign_and_removed_qualities_are_rejected_after_fresh_detail_without_vod(self):
        self.assertIn(_HLS_GCID, self._variants(self.http.get(self._url(view="variants"))))
        resources = self.provider.detail["data"]["videoResource"]
        self.provider.detail["data"]["videoResource"] = [row for row in resources if row["gcid"] != _HLS_GCID]

        for quality in ("another-files-gcid", _HLS_GCID):
            with self.subTest(quality=quality):
                self._error(self.http.get(self._url(view="resolve", quality=quality)), 404)
        self.assertEqual(self._calls(), [_DETAIL, _DETAIL, _DETAIL])

    def test_unsigned_and_tampered_identity_are_rejected_before_client_or_network(self):
        parsed = urlsplit(self.strm_url)
        signed = parse_qs(parsed.query)
        cases = [
            (parsed.path, {}, {"view": "variants"}),
            (parsed.path.replace(_FILE_ID, "foreign-file"), signed, {"view": "resolve", "quality": _HLS_GCID}),
            (parsed.path.replace(_ETAG, "tampered-etag"), signed, {"view": "variants"}),
            (parsed.path.replace(str(_SIZE), "1"), signed, {"view": "resolve", "quality": "original"}),
            (parsed.path, {**signed, "v": ["2"]}, {"view": "variants"}),
            (parsed.path, {**signed, "sig": ["0" * 64]}, {"view": "resolve", "quality": _HLS_GCID}),
            (parsed.path, {**signed, "sig": ["鸭" * 64]}, {"view": "variants"}),
            (parsed.path, {}, {"view": "unknown", "quality": "original"}),
        ]
        for path, credentials, view in cases:
            with self.subTest(path=path, view=view):
                query = {**credentials, **{key: [value] for key, value in view.items()}}
                response = self.http.get(urlunsplit(("", "", path, urlencode(query, doseq=True), "")))
                self._error(response, 403)
        self.factory.assert_not_called()
        self.assertEqual(self.provider.calls, [])

    def test_views_validate_query_and_head_before_network(self):
        for query in (
            {"view": "unknown"}, {"view": "resolve"}, {"view": "resolve", "quality": ""},
            {"view": "variants", "quality": "original"}, {"quality": "original"},
        ):
            with self.subTest(query=query):
                self._error(self.http.get(self._url(**query)), 400)
        for query in ({"view": "variants"}, {"view": "resolve", "quality": _HLS_GCID}):
            with self.subTest(head=query):
                response = self.http.head(self._url(**query), headers={"Range": "bytes=0-0"})
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.headers.get("allow"), "GET")
                self.assertEqual(response.content, b"")
                self.assertNotIn("content-range", response.headers)
        self.factory.assert_not_called()
        self.assertEqual(self.provider.calls, [])

    def test_logged_out_json_views_return_503_without_provider_requests(self):
        self.client._raw = None
        for query in ({"view": "variants"}, {"view": "resolve", "quality": "original"}):
            with self.subTest(query=query):
                self._error(self.http.get(self._url(**query)), 503)
        self.assertEqual(self.provider.calls, [])

    def test_b64_signed_strm_keeps_original_signature_redirect_and_local_head_range(self):
        file_id, etag = "目录/文件-id", "etag/片段"
        self.provider.detail["data"]["fileInfo"].update(fileId=file_id, etag=etag)
        base = build_play_url("http://testserver", file_id, etag, _SIZE, _FILENAME)
        query = parse_qs(urlsplit(base).query)
        self.assertEqual(query, {"v": ["1"], "sig": [sign_playgy(file_id, etag, _SIZE)], "enc": ["b64"]})

        resolved = self._resolved(self.http.get(self._url(base=base, view="resolve", quality=_HLS_GCID)))
        redirect = self.http.get(base)
        head = self.http.head(base, headers={"Range": "bytes=0-0"})

        self.assertEqual(resolved["variant"]["id"], _HLS_GCID)
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(redirect.headers["location"], self.provider.original_url)
        self.assertEqual(head.status_code, 206)
        self.assertEqual(head.headers["content-length"], "1")
        self.assertEqual(head.headers["content-range"], f"bytes 0-0/{_SIZE}")
        self.assertNotIn("location", head.headers)
        self.assertEqual(head.content, b"")
        self.assertEqual(self._calls(), [_DETAIL, _VOD_URL, _ORIGINAL_URL, _DETAIL])
        self.assertTrue(all(call["json"]["fileId"] == file_id for call in self.provider.calls))

    def test_zero_size_strm_defers_head_and_range_to_the_cdn(self):
        listing = guangya_module._to_file({"fileId": _FILE_ID, "fileName": _FILENAME, "etag": _ETAG})
        url = build_play_url("http://testserver", listing.file_id, listing.etag, listing.size, listing.name)

        for actual_size in (20, 0):
            with self.subTest(actual_size=actual_size):
                def serve(request):
                    self.assertEqual(str(request.url), self.provider.original_url)
                    self.assertEqual(request.method, "HEAD")
                    if not request.headers.get("range"):
                        return httpx.Response(200, headers={"Content-Length": str(actual_size)})
                    self.assertEqual(request.headers["range"], "bytes=0-0")
                    if actual_size:
                        return httpx.Response(206, headers={"Content-Length": "1", "Content-Range": f"bytes 0-0/{actual_size}"})
                    return httpx.Response(416, headers={"Content-Range": "bytes */0"})

                with httpx.Client(transport=httpx.MockTransport(serve)) as cdn:
                    head = self.http.head(url)
                    ranged = self.http.head(url, headers={"Range": "bytes=0-0"})
                    self.assertEqual((head.status_code, ranged.status_code), (307, 307))
                    self.assertNotIn("content-range", ranged.headers)
                    assert head.next_request is not None and ranged.next_request is not None
                    full, part = [
                        cdn.request(redirect.method, str(redirect.url), headers=list(redirect.headers.items()))
                        for redirect in (head.next_request, ranged.next_request)
                    ]
                    self.assertEqual((full.status_code, full.headers["content-length"]), (200, str(actual_size)))
                    expected_range = f"bytes 0-0/{actual_size}" if actual_size else "bytes */0"
                    self.assertEqual((part.status_code, part.headers["content-range"]),
                                     (206 if actual_size else 416, expected_range))

        direct = self.http.get(url)
        self.assertEqual((direct.status_code, direct.headers["location"]), (302, self.provider.original_url))
        self.assertEqual(self._calls(), [_ORIGINAL_URL])

    def test_old_positive_pointer_defers_head_after_current_version_changes(self):
        info = self.provider.detail["data"]["fileInfo"]
        info.update(etag="v1", fileSize=20)
        old = build_play_url("http://testserver", _FILE_ID, "v1", 20, _FILENAME)
        current = build_play_url("http://testserver", _FILE_ID, "v2", 40, _FILENAME)
        headers = {"Range": "bytes=25-25"}
        initial = self.http.head(old, headers=headers)
        self.assertEqual((initial.status_code, initial.headers["content-range"]), (416, "bytes */20"))

        for etag, size in (("v1", 40), ("v2", 20), ("v2", 40)):
            with self.subTest(etag=etag, size=size):
                info.update(etag=etag, fileSize=size)
                new_url = f"https://storage.invalid/{etag}-{size}.mp4"
                self.provider.original_response["data"]["signedURL"] = new_url
                stale = self.http.head(old, headers=headers)
                self.assertEqual((stale.status_code, stale.headers["location"]), (307, new_url))
                self.assertNotIn("content-range", stale.headers)

        get = self.http.get(old, headers=headers)
        self.assertEqual((get.status_code, get.headers["location"]), (302, new_url))
        assert stale.next_request is not None

        def serve(request):
            self.assertEqual(request.headers["range"], "bytes=25-25")
            return httpx.Response(206, headers={"Content-Range": "bytes 25-25/40"})

        with httpx.Client(transport=httpx.MockTransport(serve)) as cdn:
            redirected = cdn.request(stale.next_request.method, str(stale.next_request.url),
                                     headers=stale.next_request.headers)
            self.assertEqual(redirected.headers["content-range"], "bytes 25-25/40")
            self.assertEqual(cdn.get(get.headers["location"], headers=headers).headers["content-range"], "bytes 25-25/40")

        fresh = self.http.head(current, headers=headers)
        self.assertEqual((fresh.status_code, fresh.headers["content-range"]), (206, "bytes 25-25/40"))
        self.assertNotIn("location", fresh.headers)
        self.assertEqual(self._calls(), [_ORIGINAL_URL, _DETAIL] + [_DETAIL, _ORIGINAL_URL] * 3 + [_DETAIL])
        self.assertTrue(all(0 < call["timeout"] <= 2.0 for call in self.provider.calls if call["url"] == _DETAIL))

    def test_first_old_get_after_strm_version_update_reuses_the_new_link(self):
        from app.clients.guangya import GuangYaFile
        from app.modules.strm import sync_strm_incremental
        from tests.support import isolated_test_database
        from tests.test_strm_p2_incremental import _IncrementalClient

        client = _IncrementalClient({})
        with isolated_test_database(), TemporaryDirectory() as root, patch.object(
            media_proxy, "playgy_signed_urls", proxy._playgy_signed_urls,
        ):
            def sync(etag, size):
                file = client.files[_FILE_ID] = GuangYaFile(_FILE_ID, _FILENAME, False, size, etag, "s")
                change = {**vars(file), "source_id": "s", "action": "upsert", "rel_dir": ""}
                result = sync_strm_incremental("s", [change], "http://testserver", root,
                                               client=cast(GuangYaClient, client))
                self.assertEqual(result["generated"], 1)
                return Path(result["changed_strm_paths"][0]).read_text().strip()

            old = sync("v1", 20)
            self.assertEqual(self.http.get(old).headers["location"], self.provider.original_url)
            current = sync("v2", 40)
            new_url = "https://storage.invalid/replacement.mp4"
            self.provider.original_response["data"]["signedURL"] = new_url
            for url in (old, current, old):
                self.assertEqual(self.http.get(url).headers["location"], new_url)
            self.assertEqual(self._calls(), [_ORIGINAL_URL, _ORIGINAL_URL])

    def test_get_without_version_event_uses_a_bounded_cache_and_accepts_new_signed_version(self):
        now = [100.0]
        ttl = media_proxy._PLAYGY_SIGNED_URL_TTL_SECONDS
        cache = media_proxy.SignedUrlCache(ttl_seconds=ttl, clock=lambda: now[0])
        old = build_play_url("http://testserver", _FILE_ID, "v1", 20, _FILENAME)
        with patch.object(proxy, "_playgy_signed_urls", cache):
            self.assertEqual(self.http.get(old).headers["location"], self.provider.original_url)
            cache.observe_file_version(_FILE_ID, ("v1", "20"), ("v0", "10"))
            new_url = "https://storage.invalid/out-of-band.mp4"
            self.provider.original_response["data"]["signedURL"] = new_url
            self.assertEqual(self.http.get(old).headers["location"], self.provider.original_url)
            current = build_play_url("http://testserver", _FILE_ID, "v2", 40, _FILENAME)
            self.assertEqual(self.http.get(current).headers["location"], new_url)
            now[0] += ttl
            self.assertEqual(self.http.get(old).headers["location"], new_url)
        self.assertEqual(self._calls(), [_ORIGINAL_URL] * 3)

    def test_unverified_positive_pointer_defers_head_without_claiming_length(self):
        def fail_detail(call):
            if call["url"] == _DETAIL:
                raise httpx.ReadTimeout("simulated file detail timeout")

        self.provider.on_request = fail_detail
        result = self.http.head(self.strm_url, headers={"Range": "bytes=0-0"})
        self.assertEqual((result.status_code, result.headers["location"]), (307, self.provider.original_url))
        self.assertNotIn("content-range", result.headers)
        self.assertNotIn("etag", result.headers)

    def test_original_redirect_cache_uses_the_signed_etag_and_size(self):
        for etag, size, variant in (
            (_ETAG, _SIZE, "first"),
            ("etag/replacement", _SIZE, "new-etag"),
            ("etag/replacement", _SIZE + 1, "new-size"),
        ):
            with self.subTest(etag=etag, size=size):
                url = f"https://storage.invalid/{variant}.mp4?signature=local-fixture"
                self.provider.original_response["data"]["signedURL"] = url
                self.provider.detail["data"]["fileInfo"].update(etag=etag, fileSize=size)
                pointer = build_play_url("http://testserver", _FILE_ID, etag, size, _FILENAME)

                head = self.http.head(pointer)
                self.assertEqual(head.status_code, 200, head.text)
                self.assertEqual(head.headers["content-length"], str(size))
                for _repeat in range(2):
                    redirect = self.http.get(pointer)
                    self.assertEqual(redirect.status_code, 302, redirect.text)
                    self.assertEqual(redirect.headers["location"], url)
        self.assertEqual(self._calls(), [_ORIGINAL_URL, _DETAIL] * 3)

    def test_provider_failures_are_502_without_diagnostics_credentials_or_empty_success(self):
        valid = deepcopy(self.provider.detail)
        missing_file = deepcopy(valid)
        missing_file["data"].pop("fileInfo")
        wrong_file = deepcopy(valid)
        wrong_file["data"]["fileInfo"]["fileId"] = "unexpected-file"
        invalid_resources = deepcopy(valid)
        invalid_resources["data"]["videoResource"] = {"private": _PRIVATE_DETAIL}
        business_error = {"code": 42, "msg": f"{_PRIVATE_DETAIL} Authorization: Bearer {_ACCESS_TOKEN}",
                          "data": {"refresh_token": _REFRESH_TOKEN}}
        for payload in (missing_file, wrong_file, invalid_resources, business_error):
            with self.subTest(payload=payload):
                self.provider.detail = payload
                self.provider.calls.clear()
                self._error(self.http.get(self._url(view="variants")), 502)
                self.assertEqual(self._calls(), [_DETAIL])
        self.provider.detail = valid
        self.provider.calls.clear()
        self.provider.vod_responses[_HLS_GCID] = {"code": 0, "msg": "success", "data": {"urlDuration": 600}}
        self._error(self.http.get(self._url(view="resolve", quality=_HLS_GCID)), 502)
        self.assertEqual(self._calls(), [_DETAIL, _VOD_URL])

    def test_client_resolve_keeps_one_read_deadline_and_reduces_transport_budget(self):
        self.provider.on_request = lambda call: self._advance(1.25 if call["url"] == _DETAIL else 0)
        with patch.object(self.client, "_call_read", wraps=self.client._call_read) as reads:
            resolved = self.client.playback_info(_FILE_ID, quality=_HLS_GCID, timeout=2.0)

        self.assertTrue({"variant", "url", "expires_in"}.issubset(resolved))
        self.assertNotIn("protocol", resolved)
        self.assertEqual(resolved["variant"]["id"], _HLS_GCID)
        self.assertEqual(self._calls(), [_DETAIL, _VOD_URL])
        self.assertEqual([call.kwargs.get("deadline") for call in reads.call_args_list], [1002.0, 1002.0])
        self.assertEqual([call["timeout"] for call in self.provider.calls], [2.0, 0.75])

    def test_first_play_renews_credentials_and_resolves_the_same_file(self):
        rotated = "renewed-quality-fixture"
        for expires_in, rejected_endpoint in ((-10, None), (3600, _DETAIL), (3600, _VOD_URL)):
            with self.subTest(expires_in=expires_in, rejected_endpoint=rejected_endpoint), ExitStack() as stack:
                token_file = Path(stack.enter_context(TemporaryDirectory())) / "token.json"
                token_file.write_text(json.dumps({
                    "access_token": _ACCESS_TOKEN, "refresh_token": _REFRESH_TOKEN,
                    "expires_at": time() + expires_in,
                }))
                unauthorized = []

                def upstream(request):
                    url = str(request.url)
                    if request.headers["authorization"] != f"Bearer {rotated}":
                        if rejected_endpoint is None or url == rejected_endpoint:
                            unauthorized.append(url)
                            return httpx.Response(401)
                    return self.provider.request(url, method=request.method, json=json.loads(request.content))

                stack.enter_context(patch("guangyaclient.client.Client", side_effect=lambda **kwargs:
                    httpx.Client(transport=httpx.MockTransport(upstream), **kwargs)))
                refresh = stack.enter_context(patch("guangyaclient.client.post", return_value=httpx.Response(
                    200, json={"access_token": rotated, "expires_in": 3600},
                )))

                def load():
                    client = GuangYaClient(token_file)
                    stack.callback(client.close)
                    return client

                self.factory.side_effect = load
                self._variants(self.http.get(self._url(view="variants")))
                resolved = self._resolved(self.http.get(self._url(view="resolve", quality=_HLS_GCID)))
                self.assertEqual(resolved["variant"]["id"], _HLS_GCID)
                self.assertEqual(unauthorized, [rejected_endpoint] if rejected_endpoint else [])
                refresh.assert_called_once()
                self.assertEqual(json.loads(token_file.read_text())["access_token"], rotated)

    def test_playback_renews_once_after_business_or_transport_rejection(self):
        for view, sequence, expected in (
            ("variants", (200,), 200),
            ("variants", (503, 401), 200),
            ("", (401,), 302),
            ("", (200, 401), 502),
        ):
            with self.subTest(view=view, sequence=sequence), patch.object(
                self.client, "_refresh_after_unauthorized",
            ) as refresh, patch.object(proxy, "_playgy_signed_urls", media_proxy.SignedUrlCache()):
                # 每项从实际取址开始，包括相邻的两次原画请求。
                responses = iter(sequence)
                upstream = self.provider.request

                def respond(url, **kwargs):
                    status = next(responses, None)
                    if status is None:
                        return upstream(url, **kwargs)
                    if status == 200:
                        return httpx.Response(200, json={"code": 0, "data": {"code": 401}})
                    httpx.Response(status, request=httpx.Request("POST", url)).raise_for_status()
                with patch.object(self.provider, "request", side_effect=respond) as request:
                    response = self.http.get(self._url(view=view) if view else self.strm_url)
                self.assertEqual(response.status_code, expected)
                refresh.assert_called_once()
                self.assertEqual(request.call_count, len(sequence) + int(expected != 502))

    def test_quality_401_stops_after_one_retry_or_at_deadline(self):
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted), patch.object(self.client, "_refresh_after_unauthorized") as refresh:
                self.provider.calls.clear()

                def reject(call):
                    if exhausted:
                        self._advance(call["timeout"])
                    httpx.Response(401, request=httpx.Request("POST", call["url"])).raise_for_status()

                self.provider.on_request = reject
                self._error(self.http.get(self._url(view="variants")), 504 if exhausted else 502)
                self.assertEqual(self._calls(), [_DETAIL] if exhausted else [_DETAIL, _DETAIL])
                self.assertEqual(refresh.call_count, 0 if exhausted else 1)

    def test_quality_failure_log_identifies_upstream_status_without_private_url(self):
        def deny(call):
            request = httpx.Request("POST", call["url"] + "?token=" + _ACCESS_TOKEN)
            httpx.Response(403, request=request).raise_for_status()

        self.provider.on_request = deny
        with patch("app.logger._limiter_state", {}), self.assertLogs(proxy.logger, level="ERROR") as logs:
            self._error(self.http.get(self._url(view="variants")), 502)
        message = "\n".join(logs.output)
        self.assertIn("stage=variants upstream_http=403", message)
        self.assertNotIn(_ACCESS_TOKEN, message)
        self.assertNotIn(_DETAIL, message)

    def test_total_budget_exhaustion_and_transport_timeout_return_504_without_secret(self):
        for detail_exhausts_budget in (True, False):
            with self.subTest(detail_exhausts_budget=detail_exhausts_budget):
                self.clock[0] = 1000.0
                self.provider.calls.clear()

                def consume_budget(call):
                    if call["url"] == _DETAIL:
                        self._advance(call["timeout"] if detail_exhausts_budget else 3.0)
                    else:
                        self._advance(call["timeout"])
                        raise httpx.ReadTimeout(f"{_PRIVATE_DETAIL}: {_ACCESS_TOKEN}")

                self.provider.on_request = consume_budget
                self._error(self.http.get(self._url(view="resolve", quality=_HLS_GCID)), 504)
                self.assertEqual(self._calls(), [_DETAIL] if detail_exhausts_budget else [_DETAIL, _VOD_URL])
                first_timeout = self.provider.calls[0]["timeout"]
                self.assertTrue(0 < first_timeout <= 8.0)
                if not detail_exhausts_budget:
                    self.assertAlmostEqual(self.provider.calls[1]["timeout"], first_timeout - 3.0)


if __name__ == "__main__":
    unittest.main()
