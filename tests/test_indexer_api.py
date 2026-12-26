from __future__ import annotations

import asyncio
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import ANY, AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from app import config as app_config
from app.indexers import downloads as indexer_download
from app.indexers import service as indexer_service
from app.indexers.errors import IndexerChallengeRequired, IndexerQueryRejected
from app.indexers.models import (
    AggregatedIndexerResult,
    IndexerCapabilities,
    IndexerItem,
    IndexerMediaSearchRequest,
    IndexerPage,
    IndexerProviderError,
    ResolvedDownload,
)
from app.indexers.providers.base import IndexerAdapter
from app.indexers.providers.empire import EmpireAdapter
from app.main import create_app
from app.modules.download_dispatcher import DownloadInput
from app.routes import indexers_api


class FakeResultStore:
    def __init__(self, item):
        self.item = item
        self.calls = []

    def get(self, result_id):
        self.calls.append(result_id)
        if result_id == "expired":
            from app.indexers.errors import IndexerResultExpired
            raise IndexerResultExpired()
        return self.item


class FakeAdapter(IndexerAdapter):
    site_id = "nyaa"
    site_name = "Nyaa"
    default_enabled = True
    capabilities = IndexerCapabilities(True, ("magnet", "torrent"))

    def __init__(self, resolved):
        self.resolved = resolved
        self.resolve_calls = []
        self.http = SimpleNamespace(get=AsyncMock())

    async def search(self, request):
        raise AssertionError("search belongs to FakeIndexerService in these tests")

    async def resolve(self, stored_result):
        self.resolve_calls.append(stored_result)
        return self.resolved


class FakeRegistry:
    def __init__(self, adapter):
        self.adapter = adapter

    def ids(self):
        return ("nyaa",)

    def enabled_ids(self):
        return ("nyaa",)

    def get(self, site_id):
        if site_id != "nyaa":
            raise KeyError(site_id)
        return self.adapter


class FakeIndexerService:
    def __init__(self, resolved=None):
        item = IndexerItem(
            result_id="opaque-result",
            site_id="nyaa",
            site_name="Nyaa",
            title="Demo",
            download_state="ready",
            download_kinds=("magnet",),
            magnet="magnet:?xt=urn:btih:" + "a" * 40,
        )
        self.result_store = FakeResultStore(item)
        assert item.magnet is not None
        self.adapter = FakeAdapter(resolved or ResolvedDownload(kind="magnet", value=item.magnet))
        self.registry = FakeRegistry(self.adapter)
        self.search_calls = []
        self.search_sort_modes = []
        self.media_search_calls = []

    def get_result(self, result_id, *, scope="manual"):
        assert scope == "manual"
        return self.result_store.get(result_id)

    async def resolve(self, result_id, *, scope="manual"):
        item = self.result_store.get(result_id)
        return await self.adapter.resolve(item)

    async def search(self, query, page, site_ids, *, scope="manual", sort_mode="relevance_desc"):
        self.search_calls.append((query, page, site_ids))
        self.search_sort_modes.append(sort_mode)
        return AggregatedIndexerResult(
            query=query,
            page=page,
            items=[self.result_store.item],
            sites_attempted=("nyaa",),
            sites_succeeded=("nyaa",),
            errors=[],
            partial=False,
            cached=False,
        )

    async def search_media(self, request, site_ids, *, scope="manual", retry=False):
        self.media_search_calls.append((request, site_ids))
        return AggregatedIndexerResult(
            query=request.title,
            page=request.page,
            items=[self.result_store.item],
            sites_attempted=("nyaa",),
            sites_succeeded=("nyaa",),
            site_item_counts={"nyaa": 1},
            site_queries={"nyaa": "Tefuda ga Oome no Victoria"},
            site_attempt_counts={"nyaa": 2},
            errors=[],
            partial=False,
            cached=False,
        )


class FakeStatusAdapter:
    capabilities = IndexerCapabilities(False, ("torrent",))

    def __init__(self, site_id, site_name):
        self.site_id = site_id
        self.site_name = site_name


class FakeStatusRegistry:
    def __init__(self):
        self.adapters = {
            "nyaa": FakeStatusAdapter("nyaa", "Nyaa"),
            "mikan": FakeStatusAdapter("mikan", "Mikan"),
            "btbtla": FakeStatusAdapter("btbtla", "BTBtla"),
            "aipan": FakeStatusAdapter("aipan", "爱盼"),
            "dygang": FakeStatusAdapter("dygang", "电影港"),
            "ys5266": FakeStatusAdapter("ys5266", "5266影视"),
            "kpkuang": FakeStatusAdapter("kpkuang", "看片狂人"),
            "tpb": FakeStatusAdapter("tpb", "The Pirate Bay"),
            "sukebei": FakeStatusAdapter("sukebei", "Sukebei"),
        }

    def ids(self):
        return tuple(self.adapters)

    def enabled_ids(self):
        return ("nyaa",)

    def get(self, site_id):
        return self.adapters[site_id]


class IndexerAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env_patch = patch.object(app_config, "ENV_FILE", Path(self.temp.name) / "user.env")
        self.env_patch.start()
        self.cache_patch = patch.object(app_config, "_cache", {})
        self.cache_patch.start()
        self.os_patch = patch.dict(os.environ, {
            "MEDIAFLUX_INITIALIZED": "1",
            "WEB_SECRET_KEY": "indexer-api-test-secret",
            "ENV_WEB_PASSPORT": "admin",
            "ENV_WEB_PASSWORD": "123456",
            "INDEXER_SEARCH_ENABLED": "1",
        }, clear=False)
        self.os_patch.start()
        from app.modules import first_run

        first_run.refresh_startup_state()
        self.request_lookup_patch = patch(
            "app.repositories.download_requests.get_download_request_by_request_key",
            return_value=None,
        )
        self.request_lookup_patch.start()
        self.request_alias_lookup_patch = patch(
            "app.repositories.download_requests.get_download_request_by_request_keys",
            return_value=None,
        )
        self.request_alias_lookup_patch.start()
        from tests.support import initialized_web_runtime
        self._installed_runtime = initialized_web_runtime()
        self.enterContext(self._installed_runtime)
        from app import database as db
        db.init_db()
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        self._installed_runtime.__exit__(None, None, None)
        self.request_alias_lookup_patch.stop()
        self.request_lookup_patch.stop()
        self.os_patch.stop()
        from app.modules import first_run

        first_run.refresh_startup_state()
        self.cache_patch.stop()
        self.env_patch.stop()
        self.temp.cleanup()

    @staticmethod
    def _csrf(response):
        match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
        if not match:
            match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
        if not match:
            raise AssertionError("missing csrf token")
        return match.group(1)

    def authenticate(self):
        login = self.client.get("/login")
        token = self._csrf(login)
        response = self.client.post(
            "/login",
            data={"csrf_token": token, "username": "admin", "password": "123456"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/settings")
        return {"X-CSRF-Token": self._csrf(page)}

    def test_indexer_api_requires_login(self):
        self.assertEqual(self.client.get("/api/indexers/sites").status_code, 401)
        self.assertEqual(self.client.get("/api/indexers/search?q=demo").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result"], "target": "qb"},
            ).status_code,
            401,
        )

    def test_sites_and_search_return_only_public_fields(self):
        self.authenticate()
        service = FakeIndexerService()
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            sites = self.client.get("/api/indexers/sites")
            search = self.client.get("/api/indexers/search?q=Demo&page=1&sites=nyaa")
        self.assertEqual(sites.status_code, 200)
        self.assertEqual(search.status_code, 200)
        payload = search.json()
        self.assertEqual(service.search_calls, [("Demo", 1, ["nyaa"])])
        self.assertEqual(service.search_sort_modes, ["relevance_desc"])
        self.assertEqual(payload["items"][0]["result_id"], "opaque-result")
        self.assertNotIn("magnet", payload["items"][0])
        self.assertNotIn("torrent_url", payload["items"][0])
        self.assertNotIn("detail_url", payload["items"][0])

    def test_site_catalog_exposes_independent_sites_in_frontend_contract_order(self):
        self.authenticate()
        service = SimpleNamespace(
            registry=FakeStatusRegistry(),
            enabled_site_ids=frozenset({"nyaa", "btbtla", "aipan", "ys5266"}),
        )
        with patch.object(indexers_api, "get_indexer_service", return_value=service):
            response = self.client.get("/api/indexers/sites")

        self.assertEqual(response.status_code, 200)
        sites = response.json()
        self.assertEqual(
            [site["site_id"] for site in sites],
            ["nyaa", "mikan", "btbtla", "tpb", "sukebei"],
        )
        self.assertEqual(
            [site["site_name"] for site in sites],
            ["Nyaa", "Mikan", "综合", "The Pirate Bay", "Sukebei"],
        )
        self.assertEqual(
            [site["site_id"] for site in sites if site["enabled"]],
            ["nyaa", "btbtla"],
        )

    def test_real_btbtla_provider_recall_through_keyword_and_media_api(self):
        from app.indexers.providers.btbtla import BTBtlaAdapter
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from app.indexers.service import IndexerService
        from tests.test_indexer_btbtla_recall import _DETAIL, _EMPTY, _SEARCH
        from tests.test_indexer_providers import FakeHttpClient

        headers = self.authenticate()
        http = FakeHttpClient(_EMPTY)
        http.responses = [_EMPTY, _SEARCH, _DETAIL, _SEARCH, _DETAIL]
        service = IndexerService(
            registry=IndexerRegistry({'btbtla': BTBtlaAdapter(http=http)}),
            result_store=IndexerResultStore(),
        )
        try:
            with patch.object(indexers_api, 'get_indexer_service', return_value=service):
                keyword = self.client.get('/api/indexers/search', params={'q': '征途2026', 'sites': 'btbtla'})
                media = self.client.post('/api/indexers/search', headers=headers,
                    json={'title': '征途', 'year': 2026, 'media_type': 'tv', 'sites': ['btbtla']})
            for response in (keyword, media):
                with self.subTest(endpoint=response.request.method):
                    self.assertEqual(response.status_code, 200, response.text)
                    items = response.json()['items']
                    self.assertEqual(len(items), 21)
                    self.assertTrue(all('2026' in item['title'] and item['site_id'] == 'btbtla' for item in items))
                    self.assertTrue(all(item['result_id'] for item in items))
                    self.assertTrue(all('magnet' not in item and 'detail_url' not in item for item in items))
            self.assertEqual(len(http.calls), 5)
            self.assertFalse(any('/detail/10769324.html' in call['url'] for call in http.calls))
        finally:
            asyncio.run(service.aclose())

    def test_agent_only_source_cannot_be_requested_from_manual_http_api(self):
        import json

        from app.indexers.providers.aipan import AipanAdapter
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from app.indexers.service import IndexerService
        from tests.test_indexer_aipan import AIPAN_SEARCH, HASH_ONE, FakeHttp, response

        http = FakeHttp({
            AIPAN_SEARCH: response(AIPAN_SEARCH, json.dumps({"movies": [{"id": 1, "title": "三体"}]})),
            "https://www.aipan.me/api/movies/1/magnet-links": response("https://www.aipan.me/api/movies/1/magnet-links",
                json.dumps({"items": [{"kind": "magnet", "name": "三体 S01E01", "url": "magnet:?xt=urn:btih:" + HASH_ONE}]})),
        })
        http.allowed_hosts = {"www.aipan.me"}
        service = IndexerService(registry=IndexerRegistry({"aipan": AipanAdapter(http=http)}), result_store=IndexerResultStore())
        headers = self.authenticate()
        try:
            with patch.object(indexers_api, "get_indexer_service", return_value=service):
                result = self.client.post("/api/indexers/search", headers=headers,
                    json={"title": "三体", "media_type": "tv", "sites": ["aipan"]})
            self.assertEqual(result.status_code, 400, result.text)
            self.assertEqual(http.calls, [])
        finally:
            asyncio.run(service.aclose())

    def test_source_links_require_the_matching_independent_site_owner(self):
        from dataclasses import replace

        from app.indexers.registry import build_default_registry
        registry = build_default_registry()
        service = SimpleNamespace(registry=registry)
        try:
            for site_id, url in (
                ("btbtla", "https://www.btbtlb.com/tdown/1.htm"),
                ("btbtla", "https://btbtlb.com/tdown/1.htm"),
                ("aipan", "https://www.aipan.me/movie/1"),
                ("dygang", "https://www.dygang.tv/ys/20230414/1.htm"),
                ("ys5266", "https://www.5266ys.net/movie/1.html"),
            ):
                with self.subTest(url=url):
                    item = IndexerItem(site_id=site_id, site_name="irrelevant label", title="Demo", detail_url=url)
                    self.assertEqual(indexer_service._public_source_url(service, item), url)
                    self.assertIsNone(indexer_service._public_source_url(service, replace(item, site_id="nyaa")))
            for url in ("https://evil.example/1", "http://www.btbtlb.com/tdown/1.htm", "https://www.btbtlb.com:444/tdown/1.htm"):
                with self.subTest(rejected=url):
                    item = IndexerItem(site_id="btbtla", site_name="BTBtla", title="Demo", detail_url=url)
                    self.assertIsNone(indexer_service._public_source_url(service, item))
        finally:
            asyncio.run(registry.aclose())

    def test_get_search_forwards_requested_sort_mode(self):
        self.authenticate()
        service = FakeIndexerService()

        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            response = self.client.get(
                "/api/indexers/search?q=Demo&page=1&sites=nyaa&sort=published_desc"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(service.search_sort_modes, ["published_desc"])

    def test_public_search_items_include_safe_season_episode_sort_fields(self):
        item = IndexerItem(
            result_id="position-result",
            site_id="nyaa",
            site_name="Nyaa",
            title="Demo.Show.S02E11-E13.1080p.WEB-DL.mkv",
        )

        payload = indexer_service.search_item(item)

        self.assertEqual(payload["season"], 2)
        self.assertEqual(payload["episode"], 11)
        self.assertEqual(payload["episode_end"], 13)
        self.assertNotIn("magnet", payload)
        self.assertNotIn("torrent_url", payload)

    def test_every_web_sort_option_is_accepted_by_the_real_route(self):
        script = (Path(__file__).resolve().parents[1] / "app/static/js/discovery.js").read_text()
        options = script.split("const RESOURCE_SORT_OPTIONS = [", 1)[1].split("];", 1)[0]
        modes = re.findall(r"\['([^']+)'", options)
        self.assertEqual(len(modes), 7)
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            for mode in modes:
                with self.subTest(mode=mode):
                    result = self.client.post("/api/indexers/search", headers=headers, json={"title": "Demo", "sort_mode": mode})
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(service.media_search_calls[-1][0].sort_mode, mode)

    def test_public_resource_identity_is_stable_without_exposing_or_reusing_download_refs(self):
        from dataclasses import replace
        original = FakeIndexerService().result_store.item
        one = indexer_service.search_item(original)
        two = indexer_service.search_item(replace(original, result_id="new-reference", title="Demo 4K"))
        different = indexer_service.search_item(replace(original, magnet="magnet:?xt=urn:btih:" + "b" * 40))
        self.assertEqual(one["resource_key"], two["resource_key"])
        self.assertNotEqual(one["result_id"], two["result_id"])
        self.assertNotEqual(one["resource_key"], different["resource_key"])
        self.assertNotIn("magnet", one)
        self.assertNotIn("torrent_url", one)
        self.assertNotEqual(one["resource_key"], one["result_id"])

    def test_structured_media_search_uses_post_route(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        body = {
            "title": " 奇招百出的维多利亚 ",
            "original_title": "手札が多めのビクトリア",
            "english_title": "Victoria of Many Faces",
            "aliases": ["Tefuda ga Oome no Victoria"],
            "year": 2026,
            "media_type": "tv",
            "sort_mode": "published_desc",
            "season": 2,
            "episode": 11,
            "page": 1,
            "sites": ["nyaa"],
        }

        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            response = self.client.post("/api/indexers/search", json=body, headers=headers)

        self.assertEqual(response.status_code, 200)
        request, site_ids = service.media_search_calls[0]
        assert isinstance(request, IndexerMediaSearchRequest)
        self.assertEqual(request.title, "奇招百出的维多利亚")
        self.assertEqual(request.year, 2026)
        self.assertEqual(request.sort_mode, "published_desc")
        self.assertEqual(request.season, 2)
        self.assertEqual(request.episode, 11)
        self.assertEqual(site_ids, ["nyaa"] )
        status = response.json()["site_statuses"][0]
        self.assertEqual(status["query"], "Tefuda ga Oome no Victoria")
        self.assertEqual(status["attempts"], 2)
        self.assertNotIn("magnet", response.json()["items"][0])

    def test_explicit_page_retry_recovers_btbtla_detail_through_both_caches(self):
        from app.indexers.providers.btbtla import BTBtlaAdapter
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from tests.test_indexer_btbtla_recall import BTBtlaRecallTests

        headers = self.authenticate()
        http, _, _ = BTBtlaRecallTests.partial_detail_http(503)
        _, recovered = BTBtlaRecallTests.catalog_html(1)
        http.responses.append(recovered.replace(b"/tdown/1.html", b"/tdown/4.html").replace(b"E01", b"E04"))
        service = indexer_service.IndexerService(
            registry=IndexerRegistry({"btbtla": BTBtlaAdapter(http=http, page_size=2)}),
            result_store=IndexerResultStore(),
        )
        self.addCleanup(lambda: asyncio.run(service.aclose()))
        body = {"title": "Demo", "page": 2, "sites": ["btbtla"]}

        def request(**changes):
            response = self.client.post("/api/indexers/search", json=body | changes, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with patch.object(indexers_api, "get_indexer_service", return_value=service):
            page_one = request(page=1)
            partial = request()
            self.assertEqual(len(partial["items"]), 1)
            status, = partial["site_statuses"]
            self.assertEqual((status["status"], status["retryable"]), ("partial", True))
            self.assertTrue(request()["cached"])
            self.assertEqual(len(http.calls), 3)

            retried = request(retry=True)
            self.assertFalse(retried["cached"] or retried["partial"])
            [original] = partial["items"]
            self.assertCountEqual([row["title"] for row in retried["items"]], [original["title"], "Demo S01E04"])
            self.assertIn(original["resource_key"], [row["resource_key"] for row in retried["items"]])
            self.assertEqual([row["resource_key"] for row in page_one["items"]],
                             [row["resource_key"] for row in request(page=1)["items"]])
            self.assertTrue(request(retry=True)["cached"])
            self.assertEqual(len(http.calls), 4)
            self.assertTrue(http.calls[-1]["url"].endswith("/detail/bad.html"))
            for change in ({"retry": "true"}, {"retry": True, "sites": []}):
                invalid = self.client.post("/api/indexers/search", json=body | change, headers=headers)
                self.assertEqual(invalid.status_code, 400)

    def test_detail_recovery_reopens_cached_terminal_page_across_source_combinations(self):
        from app.indexers.providers.btbtla import BTBtlaAdapter
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from tests.test_indexer_btbtla_recall import BTBtlaRecallTests

        headers = self.authenticate()
        http, _, _ = BTBtlaRecallTests.partial_detail_http(503)
        first_search, _, _ = http.responses
        _, first_page = BTBtlaRecallTests.catalog_html(2)
        native_search, one = BTBtlaRecallTests.catalog_html(1)

        def resource(number):
            return one.replace(b"/tdown/1.html", f"/tdown/{number}.html".encode()).replace(b"E01", f"E{number:02}".encode())

        http.responses = [first_search + b'<a href="/search/Demo/2">next</a>', first_page, b"failure",
                          native_search.replace(b"/detail/demo.html", b"/detail/next.html"), resource(5), resource(4)]
        other = FakeAdapter(None)
        other.search = AsyncMock(side_effect=lambda request: IndexerPage([], request.page, False, True))
        service = indexer_service.IndexerService(
            registry=IndexerRegistry({"btbtla": BTBtlaAdapter(http=http, page_size=2), "nyaa": other}),
            result_store=IndexerResultStore(),
        )
        self.addCleanup(lambda: asyncio.run(service.aclose()))
        body = {"title": "Demo", "page": 2, "sites": ["btbtla"]}

        def request(**changes):
            response = self.client.post("/api/indexers/search", json=body | changes, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with patch.object(indexers_api, "get_indexer_service", return_value=service):
            page_one = request(page=1)
            self.assertTrue(page_one["partial"])
            sites = ["btbtla", "nyaa"]
            self.assertFalse(request(sites=sites)["has_more"])
            self.assertTrue(request(sites=sites)["cached"])
            self.assertFalse(request(page=3, sites=sites)["items"])
            recovered = request(page=1, retry=True)
            self.assertFalse(recovered["partial"])
            self.assertEqual([row["resource_key"] for row in recovered["items"]],
                             [row["resource_key"] for row in page_one["items"]])
            self.assertEqual([row["title"] for row in request(page=3, sites=sites)["items"]], ["Demo S01E04"])
            reopened = request(sites=sites)
            self.assertTrue(reopened["has_more"])
            self.assertFalse(reopened["cached"])
            self.assertEqual(len(http.calls), 6)

    def test_terminal_download_retries_only_missing_target_in_new_request(self):
        existing = {
            "id": 7, "status": "completed", "qb_status": "completed", "gy_status": "failed",
        }
        item = DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:" + "a" * 40, torrent_data=None)
        with patch("app.repositories.download_requests.get_download_request_by_request_key", return_value=existing), patch(
            "app.indexers.downloads.create_request", return_value={"id": 8, "created": True}
        ) as create, patch("app.indexers.downloads.dispatch_request", return_value={"ok": True}) as dispatch:
            created, request_id, _result = indexer_download._persist_and_dispatch(
                item,
                "indexer:nyaa",
                "both",
                chat_id="100",
                user_id="9",
                message_id="77",
            )
        self.assertTrue(created["created"])
        self.assertEqual(request_id, 8)
        create.assert_called_once_with(
            item, "100", "77", origin="indexer:nyaa", user_id="9"
        )
        dispatch.assert_called_once_with(8, "guangya")

    def test_manual_review_download_cannot_be_replayed_from_indexer(self):
        existing = {
            "id": 7,
            "status": "manual_review",
            "qb_status": "manual_review",
            "gy_status": "failed",
        }
        item = DownloadInput(
            kind="magnet",
            title="Demo",
            source_value="magnet:?xt=urn:btih:" + "a" * 40,
            torrent_data=None,
        )
        with patch(
            "app.repositories.download_requests.get_download_request_by_request_key",
            return_value=existing,
        ), patch(
            "app.indexers.downloads.dispatch_missing_targets"
        ) as append, patch(
            "app.indexers.downloads.create_request"
        ) as create, patch(
            "app.indexers.downloads.dispatch_request"
        ) as dispatch:
            created, request_id, result = indexer_download._persist_and_dispatch(
                item, "indexer:nyaa", "guangya"
            )

        self.assertFalse(created["created"])
        self.assertEqual(request_id, 7)
        self.assertEqual(result["status"], "duplicate")
        append.assert_not_called()
        create.assert_not_called()
        dispatch.assert_not_called()

    def test_completed_duplicate_exposes_explicit_resubmit_action(self):
        existing = {
            "id": 7,
            "status": "completed",
            "qb_status": "",
            "gy_status": "completed",
        }
        item = DownloadInput(
            kind="magnet",
            title="Demo",
            source_value="magnet:?xt=urn:btih:" + "a" * 40,
            torrent_data=None,
        )
        capabilities = {
            "qb": {"enabled": False, "reason": ""},
            "guangya": {"enabled": True, "reason": ""},
            "both": {"enabled": False, "reason": ""},
        }
        with patch(
            "app.repositories.download_requests.get_download_request_by_request_key",
            return_value=existing,
        ), patch(
            "app.indexers.downloads.download_resubmit_capabilities",
            return_value=capabilities,
        ), patch("app.indexers.downloads.create_request") as create, patch(
            "app.indexers.downloads.dispatch_request"
        ) as dispatch:
            created, request_id, result = indexer_download._persist_and_dispatch(
                item, "indexer:nyaa", "guangya"
            )

        self.assertFalse(created["created"])
        self.assertEqual(request_id, 7)
        self.assertEqual(result["existing_status"], "completed")
        self.assertTrue(result["can_resubmit"])
        self.assertEqual(result["resubmit_target"], "guangya")
        self.assertEqual(result["error"], "已有历史任务")
        create.assert_not_called()
        dispatch.assert_not_called()

    def test_cancelled_download_retries_only_missing_target(self):
        existing = {
            "id": 7,
            "status": "cancelled",
            "qb_status": "completed",
            "gy_status": "failed",
        }
        item = DownloadInput(
            kind="magnet",
            title="Demo",
            source_value="magnet:?xt=urn:btih:" + "b" * 40,
            torrent_data=None,
        )
        with patch(
            "app.repositories.download_requests.get_download_request_by_request_key",
            return_value=existing,
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 8, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={"ok": True},
        ) as dispatch:
            created, request_id, _result = indexer_download._persist_and_dispatch(
                item, "indexer:nyaa", "both"
            )

        self.assertTrue(created["created"])
        self.assertEqual(request_id, 8)
        dispatch.assert_called_once_with(8, "guangya")

    def test_public_source_url_rejects_malformed_port_without_raising(self):
        adapter = FakeAdapter(None)
        adapter.http.allowed_hosts = {"nyaa.si"}
        service = SimpleNamespace(registry=SimpleNamespace(get=lambda _site_id: adapter))
        malformed = IndexerItem(
            site_id="nyaa", site_name="Nyaa", title="Demo",
            detail_url="https://nyaa.si:99999/view/1",
        )
        self.assertIsNone(indexer_service._public_source_url(service, malformed))

    def test_search_uses_aggregated_has_more_instead_of_guessing_from_items(self):
        self.authenticate()
        service = FakeIndexerService()
        service.search = AsyncMock(return_value=AggregatedIndexerResult(
            query="Demo",
            page=1,
            items=[service.result_store.item],
            sites_attempted=("nyaa",),
            sites_succeeded=("nyaa",),
            errors=[],
            partial=False,
            cached=False,
            has_more=False,
        ))

        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            response = self.client.get("/api/indexers/search?q=Demo&page=1&sites=nyaa")

        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["has_more"], False)

    def test_search_exposes_server_derived_site_statuses_without_magnet(self):
        self.authenticate()
        service = SimpleNamespace(
            registry=FakeStatusRegistry(),
            enabled_site_ids=frozenset({"nyaa", "mikan", "btbtla"}),
            search=AsyncMock(return_value=AggregatedIndexerResult(
                query="Demo",
                page=1,
                items=[
                    IndexerItem(
                        result_id="opaque-result",
                        site_id="nyaa",
                        site_name="Nyaa",
                        title="Demo",
                    ),
                ],
                sites_attempted=("nyaa", "mikan", "btbtla"),
                sites_succeeded=("nyaa", "mikan"),
                errors=[IndexerProviderError("btbtla", "unavailable", "站点不可用")],
            )),
        )

        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            response = self.client.get("/api/indexers/search?q=Demo")

        self.assertEqual(response.status_code, 200)
        statuses = {item["site_id"]: item for item in response.json()["site_statuses"]}
        self.assertEqual(statuses["nyaa"]["status"], "success")
        self.assertEqual(statuses["mikan"]["status"], "empty")
        self.assertEqual(statuses["btbtla"]["status"], "error")
        self.assertEqual(statuses["btbtla"]["code"], "unavailable")
        self.assertIs(statuses["btbtla"]["retryable"], True)
        self.assertEqual(statuses["btbtla"]["message"], "站点暂不可用，请稍后重试")
        self.assertEqual(statuses["sukebei"]["status"], "disabled")
        self.assertIs(statuses["sukebei"]["retryable"], False)
        self.assertNotIn("magnet", response.text)

    def test_search_payload_keeps_all_nine_participating_registered_sites(self):
        from app.indexers.config import MANUAL_INDEXER_SITE_ORDER
        from app.indexers.models import IndexerSitePageState

        sites = ("nyaa", "sukebei", "mikan", "btbtla", "aipan", "dygang", "ys5266", "kpkuang", "tpb")
        service = SimpleNamespace(registry=FakeStatusRegistry(), enabled_site_ids=frozenset(MANUAL_INDEXER_SITE_ORDER))
        result = AggregatedIndexerResult(query="Demo", page=2, items=[], sites_attempted=sites,
                                         sites_succeeded=sites, partial=False, complete=True)
        full = indexer_service.search_payload(service, result)
        expected = [*MANUAL_INDEXER_SITE_ORDER, "aipan", "dygang", "ys5266", "kpkuang"]
        self.assertEqual([site["site_id"] for site in full["site_statuses"]], expected)
        self.assertEqual(full["sites_attempted"], list(sites))
        self.assertTrue(all(site["status"] == "empty" for site in full["site_statuses"]))
        self.assertFalse(full["partial"])
        self.assertFalse(full["has_more"])

        result.sites_succeeded = tuple(site for site in sites if site not in {"aipan", "kpkuang"})
        result.errors = [IndexerProviderError("aipan", "timeout", "cookie=private"),
                         IndexerProviderError("ys5266", "coverage_limited", "private limit detail"),
                         IndexerProviderError("kpkuang", "challenge_required", "token=private")]
        result.site_item_counts = {"dygang": 2, "ys5266": 1}
        result.site_collected_counts = {"dygang": 2, "ys5266": 4}
        result.site_truncated_counts = {"ys5266": 3}
        result.site_page_states = {"dygang": IndexerSitePageState(True, 2, True, 3),
                                  "aipan": IndexerSitePageState(False, 2, None, None)}
        result.partial, result.complete, result.has_more = True, False, True
        partial = indexer_service.search_payload(service, result)
        statuses = {site["site_id"]: site for site in partial["site_statuses"]}
        self.assertEqual(list(statuses), expected)
        self.assertEqual((statuses["aipan"]["status"], statuses["aipan"]["code"]), ("error", "timeout"))
        self.assertEqual((statuses["kpkuang"]["status"], statuses["kpkuang"]["code"]), ("error", "challenge_required"))
        self.assertEqual((statuses["ys5266"]["status"], statuses["ys5266"]["truncated_count"]), ("partial", 3))
        self.assertEqual((statuses["dygang"]["status"], statuses["dygang"]["has_more"], statuses["dygang"]["next_page"]),
                         ("success", True, 3))
        self.assertEqual((statuses["aipan"]["has_more"], statuses["aipan"]["next_page"]), (None, None))
        self.assertTrue(partial["partial"] and partial["has_more"] and partial["truncated"])
        self.assertFalse(partial["complete"])
        self.assertNotIn("private", str(partial))

        result.sites_attempted += ("not-registered",)
        self.assertEqual([site["site_id"] for site in indexer_service.search_site_statuses(service, result)], expected)

    def test_capped_search_reports_counts_without_false_site_failure(self):
        service = SimpleNamespace(registry=FakeStatusRegistry(), enabled_site_ids=frozenset({"nyaa"}))
        result = AggregatedIndexerResult(
            query="Demo", page=1, items=[], sites_attempted=("nyaa",), sites_succeeded=("nyaa",),
            site_item_counts={"nyaa": 40}, site_collected_counts={"nyaa": 60}, site_truncated_counts={"nyaa": 20},
        )
        payload = indexer_service.search_payload(service, result)
        self.assertTrue(payload["truncated"])
        self.assertFalse(payload["partial"])
        self.assertFalse(payload["has_more"])
        status = next(row for row in payload["site_statuses"] if row["site_id"] == "nyaa")
        self.assertEqual((status["collected_count"], status["truncated_count"]), (60, 20))
        self.assertEqual(status["status"], "success")
        self.assertIn("候选上限", status["message"])

    def test_search_status_preserves_failed_source_when_another_source_succeeds(self):
        service = SimpleNamespace(registry=FakeStatusRegistry(), enabled_site_ids=frozenset({"btbtla", "mikan"}))
        result = AggregatedIndexerResult(
            query="Demo", page=1, items=[], sites_attempted=("btbtla", "mikan"),
            sites_succeeded=("mikan",), site_item_counts={"mikan": 2},
            errors=[IndexerProviderError("btbtla", "unavailable", "索引站点暂不可用")], partial=True,
        )
        statuses = {row["site_id"]: row for row in indexer_service.search_site_statuses(service, result)}
        self.assertEqual(statuses["btbtla"]["status"], "error")
        self.assertEqual(statuses["mikan"]["status"], "success")
        self.assertTrue(statuses["btbtla"]["retryable"])

    def test_search_maps_query_rejection_and_challenge_without_retry_or_private_detail(self):
        self.authenticate()
        private_html = "<html>private cookie=secret; upstream diagnostic</html>"
        rejected = IndexerQueryRejected(private_html)
        challenge = IndexerChallengeRequired(private_html)
        detail_error = EmpireAdapter(
            site_id="ys5266",
            site_name="5266影视",
            base_url="https://www.5266ys.net/",
            http=object(),
        )._detail_error(challenge)
        self.assertEqual(detail_error.site_id, "ys5266")

        healthy_item = IndexerItem(
            result_id="healthy-result",
            site_id="mikan",
            site_name="Mikan",
            title="Healthy candidate",
        )
        result = AggregatedIndexerResult(
            query="Demo",
            page=1,
            items=[healthy_item],
            sites_attempted=("dygang", "ys5266", "mikan"),
            sites_succeeded=("mikan",),
            site_item_counts={"mikan": 1},
            errors=[
                IndexerProviderError("dygang", rejected.code, rejected.public_message),
                detail_error,
            ],
            partial=True,
        )
        service = SimpleNamespace(
            registry=FakeStatusRegistry(),
            enabled_site_ids=frozenset({"dygang", "ys5266", "mikan"}),
            search=AsyncMock(return_value=result),
        )

        with (
            patch("app.routes.indexers_api.get_indexer_service", return_value=service),
            patch.object(indexer_service, "_public_source_url", return_value=None),
        ):
            response = self.client.get("/api/indexers/search?q=Demo")

        self.assertEqual(response.status_code, 200)
        service.search.assert_awaited_once()
        payload = response.json()
        self.assertEqual(payload["items"][0]["title"], "Healthy candidate")
        self.assertTrue(payload["partial"])
        statuses = {row["site_id"]: row for row in payload["site_statuses"]}
        self.assertEqual((statuses["dygang"]["status"], statuses["dygang"]["code"]),
                         ("error", "query_rejected"))
        self.assertEqual((statuses["ys5266"]["status"], statuses["ys5266"]["code"]),
                         ("error", "challenge_required"))
        self.assertFalse(statuses["dygang"]["retryable"])
        self.assertFalse(statuses["ys5266"]["retryable"])
        self.assertEqual(indexer_service._safe_site_error(result.errors[0]), ("query_rejected", rejected.public_message, False))
        code, message, retryable = indexer_service._safe_site_error(detail_error)
        self.assertEqual(code, "challenge_required")
        self.assertIn("人机验证", message)
        self.assertFalse(retryable)
        self.assertNotIn(private_html, response.text)

    def test_search_site_statuses_use_pre_dedupe_item_counts(self):
        self.authenticate()
        service = SimpleNamespace(
            registry=FakeStatusRegistry(),
            enabled_site_ids=frozenset({"nyaa", "mikan"}),
            search=AsyncMock(return_value=AggregatedIndexerResult(
                query="Demo",
                page=1,
                items=[
                    IndexerItem(
                        result_id="opaque-result",
                        site_id="nyaa",
                        site_name="Nyaa",
                        title="Shared hash",
                    ),
                ],
                sites_attempted=("nyaa", "mikan"),
                sites_succeeded=("nyaa", "mikan"),
                site_item_counts={"nyaa": 1, "mikan": 1},
            )),
        )

        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            response = self.client.get("/api/indexers/search?q=Demo")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["items"]), 1)
        statuses = {item["site_id"]: item for item in response.json()["site_statuses"]}
        self.assertEqual(statuses["nyaa"]["status"], "success")
        self.assertEqual(statuses["nyaa"]["count"], 1)
        self.assertEqual(statuses["mikan"]["status"], "success")
        self.assertEqual(statuses["mikan"]["count"], 1)

    def test_download_resolves_opaque_result_and_dispatches_magnet(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service), \
             patch("app.indexers.downloads.normalize_download_url", return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None)) as normalize, \
             patch("app.indexers.downloads.create_request", return_value={"id": 31, "created": True}) as create, \
             patch("app.indexers.downloads.dispatch_request", return_value={"ok": True, "status": "submitted", "succeeded": ["qb"], "failed": []}) as dispatch:
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "qb"},
                headers=headers,
            )
        self.assertEqual(response.status_code, 200)
        normalize.assert_called_once_with("magnet:?xt=urn:btih:" + "a" * 40)
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["origin"], "indexer:nyaa")
        dispatch.assert_called_once_with(31, "qb", qb_save_path="", qb_category="", qb_runtime_config=ANY)
        self.assertNotIn("magnet", response.text)

    def test_download_accepts_both_target(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb", "guangya"],
                "failed": [],
            },
        ) as dispatch:
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "both"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        dispatch.assert_called_once_with(31, "both", qb_save_path="", qb_category="", gy_target_dir="0",
                                         gy_target_name="默认目录", qb_runtime_config=ANY, guangya_credential_generation=0)

    def test_download_duplicate_returns_history_resubmit_contract(self):
        headers = self.authenticate()
        item = {
            "result_id": "opaque-result",
            "ok": False,
            "request_id": 31,
            "created": False,
            "target": "guangya",
            "status": "duplicate",
            "succeeded": [],
            "failed": [],
            "duplicate": True,
            "error": "已有历史任务",
            "existing_status": "completed",
            "can_resubmit": True,
            "resubmit_target": "guangya",
        }
        with patch("app.routes.indexers_api.get_indexer_service", return_value=FakeIndexerService()), patch(
            "app.routes.indexers_api.download_indexer_result",
            new=AsyncMock(return_value=item),
        ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "guangya"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 409)
        payload = response.json()
        self.assertEqual(payload["existing_status"], "completed")
        self.assertTrue(payload["can_resubmit"])
        self.assertEqual(payload["resubmit_target"], "guangya")

    def test_indexer_history_resubmit_dispatches_successor(self):
        headers = self.authenticate()
        result = {
            "ok": True,
            "status": "submitted",
            "request_id": 32,
            "created": True,
            "succeeded": ["guangya"],
            "failed": [],
            "duplicate": False,
            "error": "",
        }
        with patch(
            "app.routes.indexers_api.resubmit_indexer_download_request",
            return_value=result,
        ) as resubmit:
            response = self.client.post(
                "/api/indexers/download/resubmit",
                json={"request_id": 31, "target": "guangya"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source_request_id"], 31)
        self.assertEqual(payload["request_id"], 32)
        resubmit.assert_called_once_with(31, "guangya")

    def test_download_both_reports_sanitized_partial_targets(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb", "internal-success"],
                "failed": ["guangya", "magnet:?xt=urn:btih:secret"],
                "error": (
                    "guangya: private https://indexer.example/details/1 "
                    "https://indexer.example/demo.torrent b'torrent-bytes'"
                ),
            },
        ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "both"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload.get("status"), "partial")
        self.assertEqual(payload.get("succeeded"), ["qb"])
        self.assertEqual(payload.get("failed"), ["guangya"])
        self.assertEqual(payload["error"], "光鸭提交失败")
        self.assertNotIn("internal-success", response.text)
        self.assertNotIn("magnet:", response.text)
        self.assertNotIn(".torrent", response.text)
        self.assertNotIn("/details/", response.text)
        self.assertNotIn("torrent-bytes", response.text)

    def test_download_hides_internal_dispatch_errors(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": False,
                "status": "failed",
                "succeeded": [],
                "failed": ["qb"],
                "error": (
                    "RuntimeError: secret magnet:?xt=urn:btih:deadbeef "
                    "https://indexer.example/demo.torrent "
                    "https://indexer.example/details/1 b'torrent-bytes'"
                ),
            },
        ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "下载提交失败")
        self.assertNotIn("RuntimeError", response.text)
        self.assertNotIn("magnet:", response.text)
        self.assertNotIn(".torrent", response.text)
        self.assertNotIn("/details/", response.text)
        self.assertNotIn("torrent-bytes", response.text)

    def test_download_exposes_known_guangya_failure_without_internal_details(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        for reason, expected in (
            ("资源中没有符合下载规则的文件", "光鸭未找到符合下载规则的文件"),
            ("文件违规", "光鸭返回：文件违规"),
        ):
            with self.subTest(reason=reason):
                with patch(
                    "app.routes.indexers_api.get_indexer_service",
                    return_value=service,
                ), patch(
                    "app.indexers.downloads.normalize_download_url",
                    return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
                ), patch(
                    "app.indexers.downloads.create_request",
                    return_value={"id": 31, "created": True},
                ), patch(
                    "app.indexers.downloads.dispatch_request",
                    return_value={
                        "ok": False,
                        "status": "failed",
                        "succeeded": [],
                        "failed": ["guangya"],
                        "error": f"guangya: {reason}：解析器标记为排除 "
                        "magnet:?xt=urn:btih:secret https://indexer.example/demo.torrent",
                    },
                ):
                    response = self.client.post(
                        "/api/indexers/download",
                        json={"result_id": "opaque-result", "target": "guangya"},
                        headers=headers,
                    )

                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["error"], expected)
                self.assertNotIn("magnet:", response.text)
                self.assertNotIn("indexer.example", response.text)
                self.assertNotIn("解析器标记为排除", response.text)

    def test_download_preserves_unknown_submission_as_manual_review(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": False,
                "status": "submitted",
                "succeeded": [],
                "failed": ["guangya"],
                "outcome_unknown": True,
                "review_required": True,
                "error": "guangya: timeout magnet:?xt=urn:btih:secret",
            },
        ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "guangya"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 502)
        payload = response.json()
        self.assertEqual(payload["status"], "manual_review")
        self.assertEqual(
            payload["error"],
            "下载后端提交结果未知，请先核对下载器，勿直接重复提交",
        )
        self.assertNotIn("timeout", response.text)
        self.assertNotIn("magnet:", response.text)

    def test_download_preserves_mixed_unknown_submission_as_manual_review(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(
                kind="magnet",
                title="Demo",
                source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                torrent_data=None,
            ),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": ["guangya"],
                "outcome_unknown": True,
                "review_required": True,
                "error": "guangya: timeout magnet:?xt=urn:btih:secret",
            },
        ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "both"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 502)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "manual_review")
        self.assertEqual(payload["succeeded"], ["qb"])
        self.assertEqual(payload["failed"], ["guangya"])
        self.assertEqual(
            payload["error"],
            "部分下载后端已提交，其余结果待核对，请先核对下载器，勿直接重复提交",
        )
        self.assertNotIn("timeout", response.text)
        self.assertNotIn("magnet:", response.text)

    def test_download_fetches_and_validates_torrent_server_side(self):
        headers = self.authenticate()
        resolved = ResolvedDownload(kind="torrent", value="https://nyaa.si/download/1.torrent", filename="demo.torrent")
        service = FakeIndexerService(resolved)
        cast(Mock, service.adapter.http.get).return_value = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/x-bittorrent"},
            body=b"torrent-bytes",
        )
        item = DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None)
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service), \
             patch("app.indexers.downloads.torrent_download_input", return_value=item) as torrent_input, \
             patch("app.indexers.downloads.create_request", return_value={"id": 41, "created": True}), \
             patch("app.indexers.downloads.dispatch_request", return_value={"ok": True, "status": "submitted", "succeeded": ["guangya"], "failed": []}):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "guangya"},
                headers=headers,
            )
        self.assertEqual(response.status_code, 200)
        service.adapter.http.get.assert_awaited_once_with("https://nyaa.si/download/1.torrent")
        torrent_input.assert_called_once_with("demo.torrent", b"torrent-bytes")

    def test_download_accepts_provider_resolved_torrent_bytes_without_refetching(self):
        headers = self.authenticate()
        resolved = ResolvedDownload(kind="torrent", value=b"provider-torrent-bytes", filename="demo.torrent")
        service = FakeIndexerService(resolved)
        item = DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None)
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service), \
             patch("app.indexers.downloads.torrent_download_input", return_value=item) as torrent_input, \
             patch("app.indexers.downloads.create_request", return_value={"id": 42, "created": True}), \
             patch("app.indexers.downloads.dispatch_request", return_value={"ok": True, "status": "submitted", "succeeded": ["qb"], "failed": []}):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        service.adapter.http.get.assert_not_awaited()
        torrent_input.assert_called_once_with("demo.torrent", b"provider-torrent-bytes")

    def test_download_rejects_oversized_provider_resolved_torrent_bytes(self):
        headers = self.authenticate()
        resolved = ResolvedDownload(kind="torrent", value=b"x" * 9, filename="large.torrent")
        service = FakeIndexerService(resolved)
        service.adapter.http.max_response_bytes = 8
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service), \
             patch("app.indexers.downloads.torrent_download_input") as torrent_input, \
             patch(
                 "app.indexers.downloads.create_request",
                 return_value={"id": 43, "created": True},
             ) as create, patch(
                 "app.indexers.downloads.dispatch_request",
                 return_value={"ok": True},
             ):
            response = self.client.post(
                "/api/indexers/download",
                json={"result_id": "opaque-result", "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["code"], "response_too_large")
        service.adapter.http.get.assert_not_awaited()
        torrent_input.assert_not_called()
        create.assert_not_called()

    def test_download_rejects_expired_result_and_invalid_target(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch("app.routes.indexers_api.get_indexer_service", return_value=service):
            expired = self.client.post(
                "/api/indexers/download", json={"result_id": "expired", "target": "qb"}, headers=headers
            )
            invalid = self.client.post(
                "/api/indexers/download", json={"result_id": "opaque-result", "target": "aria2"}, headers=headers
            )
        self.assertEqual(expired.status_code, 410)
        self.assertEqual(invalid.status_code, 400)

    def test_pre_reload_result_is_missing_and_never_reaches_download_dispatch(self):
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore

        headers = self.authenticate()
        previous = FakeIndexerService()
        previous_store = IndexerResultStore()
        old_id = previous_store.put(previous.result_store.item)
        fresh = indexer_service.IndexerService(
            registry=IndexerRegistry({"nyaa": previous.adapter}),
            result_store=IndexerResultStore(),
            enabled_site_ids=(),
        )
        with (
            patch("app.routes.indexers_api.get_indexer_service", return_value=fresh),
            patch.object(indexer_download, "create_request") as create,
        ):
            result = self.client.post(
                "/api/indexers/download", json={"result_id": old_id, "target": "qb"}, headers=headers,
            )
        self.assertEqual(result.status_code, 404, result.text)
        self.assertEqual(result.json()["code"], "result_not_found")
        self.assertEqual(previous.adapter.resolve_calls, [])
        create.assert_not_called()

    def test_batch_download_returns_ordered_partial_summary(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": [],
            },
        ) as dispatch:
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result", "expired", "opaque-result"], "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            [item["result_id"] for item in payload["items"]],
            ["opaque-result", "expired"],
        )
        self.assertEqual(payload["summary"], {
            "total": 2,
            "succeeded": 1,
            "partial": 0,
            "review_required": 0,
            "failed": 1,
            "duplicate": 0,
        })
        self.assertTrue(payload["ok"])
        dispatch.assert_called_once_with(31, "qb", qb_save_path="", qb_category="", qb_runtime_config=ANY)

    def test_batch_download_counts_real_both_partial_separately(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": ["guangya"],
            },
        ):
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result"], "target": "both"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["items"][0]["status"], "partial")
        self.assertEqual(payload["summary"], {
            "total": 1,
            "succeeded": 0,
            "partial": 1,
            "review_required": 0,
            "failed": 0,
            "duplicate": 0,
        })

    def test_batch_download_counts_unknown_submission_as_review_required(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(
                kind="magnet",
                title="Demo",
                source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                torrent_data=None,
            ),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": False,
                "status": "submitted",
                "succeeded": [],
                "failed": ["guangya"],
                "outcome_unknown": True,
                "review_required": True,
                "error": "private timeout magnet:?xt=urn:btih:secret",
            },
        ) as dispatcher:
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result"], "target": "guangya"},
                headers=headers,
            )
            dispatcher.return_value["results"] = {
                "guangya": {"ok": False, "outcome_unknown": True, "task_ids": ["private-task"]},
            }
            with_evidence = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result"], "target": "guangya"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["items"][0]["status"], "manual_review")
        self.assertNotIn("unknown_targets", payload["items"][0])
        self.assertEqual(payload["summary"], {
            "total": 1,
            "succeeded": 0,
            "partial": 0,
            "review_required": 1,
            "failed": 0,
            "duplicate": 0,
        })
        self.assertEqual(
            payload["items"][0]["error"],
            "下载后端提交结果未知，请先核对下载器，勿直接重复提交",
        )
        self.assertNotIn("private timeout", response.text)
        self.assertNotIn("magnet:", response.text)
        self.assertEqual(with_evidence.status_code, 200)
        self.assertEqual(with_evidence.json(), {**payload, "items": [{**payload["items"][0], "unknown_targets": ["guangya"]}]})
        self.assertNotIn("private-task", with_evidence.text)

    def test_batch_preserves_request_and_peer_when_submission_receipt_write_fails(self):
        import json
        from sqlite3 import OperationalError

        from app import database as db
        from app.modules import download_dispatcher as dispatcher
        from app.repositories import download_requests as requests_repo
        from tests.support import assert_present

        # 其余 API 用例隔离重复查询，此处保留真实请求查重、目标认领与回执事务。
        self.request_lookup_patch.stop()
        self.request_alias_lookup_patch.stop()
        headers = self.authenticate()
        finalize = requests_repo._finalize_download_request_submission_conn
        commit_receipt = requests_repo.finalize_download_request_submission
        task_ids = ["9101", "9102"]

        def submit(target):
            response = self.client.post(
                "/api/indexers/download/batch", headers=headers,
                json={"result_ids": ["opaque-result"], "target": target},
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        cases = (
            ("", 1, False),
            ("submitted", 0, False),
            ("submitted", 1, False),
            ("submitted", 0, True),
            ("submitting", 1, False),
            ("submitting", 2, False),
        )
        for digit, (qb_status, write_failures, lost_commit_ack) in enumerate(cases, 1):
            with self.subTest(qb_status=qb_status, write_failures=write_failures, lost_commit_ack=lost_commit_ack):
                torrent_id = str(digit) * 40
                magnet = "magnet:?xt=urn:btih:" + torrent_id
                service = FakeIndexerService(ResolvedDownload(kind="magnet", value=magnet))
                write_attempts = []

                def interrupt_receipt(conn, request_id, targets, **updates):
                    status = finalize(conn, request_id, targets, **updates)
                    if targets == ("guangya",) and updates.get("gy_status") == "submitted":
                        write_attempts.append(request_id)
                        if len(write_attempts) <= write_failures:
                            raise OperationalError("fixture receipt transaction interrupted before commit")
                    return status

                def acknowledge_receipt(request_id, targets, *args, **updates):
                    status = commit_receipt(request_id, targets, *args, **updates)
                    if (lost_commit_ack and targets == ("guangya",)
                            and updates.get("gy_status") == "submitted" and len(write_attempts) == 1):
                        raise OperationalError("fixture receipt committed without acknowledgement")
                    return status

                with (
                    patch.object(indexers_api, "get_indexer_service", return_value=service),
                    patch.object(indexer_download, "download_target_readiness", return_value={"qb": True, "guangya": True}),
                    patch.object(indexer_download, "guangya_download_credential_generation", return_value=1),
                    patch.object(dispatcher, "_submit_qb", return_value={"ok": True, "task_id": torrent_id}) as qb,
                    patch.object(dispatcher, "_submit_guangya", return_value={
                        "ok": True, "task_id": task_ids[0], "task_ids": task_ids, "batch_count": len(task_ids),
                    }) as cloud,
                    patch.object(requests_repo, "_finalize_download_request_submission_conn", side_effect=interrupt_receipt),
                    patch.object(requests_repo, "finalize_download_request_submission", side_effect=acknowledge_receipt),
                ):
                    request_id = None
                    if qb_status == "submitted":
                        request_id = submit("qb")["items"][0]["request_id"]
                        qb.assert_called_once()
                    elif qb_status == "submitting":
                        source = dispatcher.normalize_download_url(magnet)
                        request_id = dispatcher.create_request(source, "", "", origin="indexer:nyaa")["id"]
                        self.assertTrue(requests_repo.claim_download_request(request_id, "qb"))

                    target = "both" if qb_status == "submitting" else "guangya"
                    payload = submit(target)
                    cloud.assert_called_once()
                    claimed_request_id = cloud.call_args.args[0]["id"]
                    if request_id is not None:
                        self.assertEqual(claimed_request_id, request_id)
                    row = assert_present(requests_repo.get_download_request(claimed_request_id))
                    self.assertEqual((row["qb_status"], row["qb_task_id"]),
                                     (qb_status, torrent_id if qb_status == "submitted" else ""))
                    item = payload["items"][0]
                    self.assertEqual(item["request_id"], claimed_request_id)
                    self.assertEqual(item["created"], request_id is None)
                    self.assertEqual(payload["summary"]["failed"], 0)
                    self.assertEqual(write_attempts, [claimed_request_id] * (2 if write_failures or lost_commit_ack else 1))
                    self.assertEqual((row["gy_task_id"], json.loads(row["gy_task_ids"]), row["gy_batch_count"]),
                                     (task_ids[0], task_ids, len(task_ids)))
                    if write_failures == 2:
                        self.assertEqual(payload["summary"]["review_required"], 1)
                        self.assertNotIn("unknown_targets", item)
                        self.assertEqual((item["status"], row["status"], row["gy_status"]),
                                         ("manual_review", "manual_review", "manual_review"))
                    else:
                        self.assertEqual(payload["summary"]["succeeded"], 1)
                        self.assertEqual((item["status"], row["gy_status"]), ("submitted", "submitted"))
                        with db.get_conn() as conn:
                            cloud_logs = conn.execute(
                                "SELECT backend_task_id FROM download_log WHERE request_id=? AND source='guangya'",
                                (claimed_request_id,),
                            ).fetchall()
                        self.assertEqual([log["backend_task_id"] for log in cloud_logs], [task_ids[0]])
                    repeat = submit(target)["items"][0]
                    self.assertEqual((repeat["status"], repeat["request_id"]), ("duplicate", claimed_request_id))
                    cloud.assert_called_once()
                    self.assertEqual(qb.call_count, int(qb_status == "submitted"))

    def test_batch_download_limits_concurrency_to_three(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        active = 0
        max_active = 0

        async def resolve(result_id, *, scope="manual"):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            return service.adapter.resolved

        service.resolve = resolve
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": [],
            },
        ):
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": [f"result-{index}" for index in range(6)], "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(max_active, 3)
        self.assertEqual(
            [item["result_id"] for item in response.json()["items"]],
            [f"result-{index}" for index in range(6)],
        )

    def test_sync_dispatch_runs_off_loop_so_ticker_keeps_running(self):
        service = FakeIndexerService()
        dispatch_started = threading.Event()
        dispatch_finished = threading.Event()
        ticks_during_dispatch = 0

        def blocking_dispatch(request_id, target, **_options):
            dispatch_started.set()
            time.sleep(0.08)
            dispatch_finished.set()
            return {
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": [],
            }

        async def scenario():
            async def ticker():
                nonlocal ticks_during_dispatch
                while not dispatch_finished.is_set():
                    await asyncio.sleep(0.005)
                    if dispatch_started.is_set() and not dispatch_finished.is_set():
                        ticks_during_dispatch += 1

            ticker_task = asyncio.create_task(ticker())
            try:
                with patch(
                    "app.indexers.downloads.normalize_download_url",
                    return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
                ), patch(
                    "app.repositories.download_requests.get_download_request_by_request_key",
                    return_value=None,
                ), patch(
                    "app.indexers.downloads.create_request",
                    return_value={"id": 31, "created": True},
                ), patch(
                    "app.indexers.downloads.dispatch_request",
                    side_effect=blocking_dispatch,
                ):
                    result = await indexers_api.download_indexer_result(service, "opaque-result", "qb")
            finally:
                await ticker_task
            return result

        result = asyncio.run(scenario())

        self.assertTrue(result["ok"])
        self.assertGreaterEqual(ticks_during_dispatch, 3)

    def test_two_concurrent_batch_lifecycles_share_total_capacity_three(self):
        service = FakeIndexerService()
        state_lock = threading.Lock()
        request_ids = iter(range(100, 108))
        active = 0
        max_active = 0

        async def resolve(result_id, *, scope="manual"):
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            return service.adapter.resolved

        def dispatch(request_id, target, **_options):
            nonlocal active
            time.sleep(0.01)
            with state_lock:
                active -= 1
            return {
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": [],
            }

        service.resolve = resolve

        async def scenario():
            async def run_batch(prefix):
                return await asyncio.gather(*(
                    indexers_api.download_indexer_result_public(service, f"{prefix}-{index}", "qb")
                    for index in range(4)
                ))

            with patch(
                "app.indexers.downloads.normalize_download_url",
                return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
            ), patch(
                "app.indexers.downloads.create_request",
                side_effect=lambda *args, **kwargs: {"id": next(request_ids), "created": True},
            ), patch(
                "app.indexers.downloads.dispatch_request",
                side_effect=dispatch,
            ):
                return await asyncio.gather(run_batch("first"), run_batch("second"))

        batches = asyncio.run(scenario())

        self.assertEqual([len(batch) for batch in batches], [4, 4])
        self.assertLessEqual(max_active, 3)

    def test_batch_download_rejects_invalid_payload_boundaries(self):
        headers = self.authenticate()
        invalid_payloads = [
            None,
            [],
            {"result_ids": [], "target": "qb"},
            {"result_ids": "opaque-result", "target": "qb"},
            {"result_ids": [f"result-{index}" for index in range(51)], "target": "qb"},
            {"result_ids": ["x" * 129], "target": "qb"},
            {"result_ids": [""], "target": "qb"},
            {"result_ids": [31], "target": "qb"},
            {"result_ids": ["opaque-result"], "target": "aria2"},
        ]

        with patch("app.routes.indexers_api.get_indexer_service") as get_service:
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    response = self.client.post(
                        "/api/indexers/download/batch",
                        json=payload,
                        headers=headers,
                    )
                    self.assertEqual(response.status_code, 400)
            get_service.assert_not_called()

    def test_batch_download_accepts_fifty_unique_ids_after_deduplication(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        result_ids = [f"result-{index}" for index in range(50)] + ["result-0"]
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": True,
                "status": "submitted",
                "succeeded": ["qb"],
                "failed": [],
            },
        ):
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": result_ids, "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["summary"]["total"], 50)
        self.assertEqual(
            [item["result_id"] for item in response.json()["items"]],
            result_ids[:50],
        )

    def test_batch_download_counts_dispatch_duplicates_separately(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            side_effect=[
                {
                    "ok": True,
                    "status": "submitted",
                    "succeeded": ["qb"],
                    "failed": [],
                },
                {
                    "ok": False,
                    "duplicate": True,
                    "error": "internal duplicate claim detail",
                },
            ],
        ):
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["one", "two"], "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["summary"], {
            "total": 2,
            "succeeded": 1,
            "partial": 0,
            "review_required": 0,
            "failed": 0,
            "duplicate": 1,
        })
        duplicate_item = next(item for item in response.json()["items"] if item["status"] == "duplicate")
        self.assertEqual(duplicate_item["error"], "该下载请求已提交或正在处理")
        self.assertNotIn("internal duplicate claim detail", response.text)

    def test_batch_download_contains_invalid_data_and_unexpected_exceptions(self):
        headers = self.authenticate()
        invalid_service = FakeIndexerService(ResolvedDownload(
            kind="torrent",
            value=b"not-a-valid-torrent",
            filename="secret.torrent",
        ))
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=invalid_service,
        ):
            invalid = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["invalid"], "target": "qb"},
                headers=headers,
            )

        exploding_service = FakeIndexerService()
        exploding_service.resolve = AsyncMock(
            side_effect=RuntimeError(
                "private https://indexer.example/details/1 magnet:?xt=urn:btih:secret"
            )
        )
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=exploding_service,
        ):
            unexpected = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["explode"], "target": "qb"},
                headers=headers,
            )

        self.assertEqual(invalid.status_code, 200)
        self.assertEqual(invalid.json()["items"][0]["error"], "资源下载数据无效")
        self.assertNotIn("not-a-valid-torrent", invalid.text)
        self.assertNotIn("secret.torrent", invalid.text)
        self.assertEqual(unexpected.status_code, 200)
        self.assertEqual(unexpected.json()["items"][0]["error"], "下载处理失败")
        self.assertNotIn("/details/", unexpected.text)
        self.assertNotIn("magnet:", unexpected.text)

    def test_batch_download_exposes_only_public_fields_and_hides_internal_errors(self):
        headers = self.authenticate()
        service = FakeIndexerService()
        internal_error = (
            "RuntimeError: secret magnet:?xt=urn:btih:deadbeef "
            "https://indexer.example/demo.torrent "
            "https://indexer.example/details/1 b'torrent-bytes'"
        )
        with patch(
            "app.routes.indexers_api.get_indexer_service",
            return_value=service,
        ), patch(
            "app.indexers.downloads.normalize_download_url",
            return_value=DownloadInput(kind="magnet", title="Demo", source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", torrent_data=None),
        ), patch(
            "app.indexers.downloads.create_request",
            return_value={"id": 31, "created": True},
        ), patch(
            "app.indexers.downloads.dispatch_request",
            return_value={
                "ok": False,
                "status": "failed",
                "succeeded": [],
                "failed": ["qb"],
                "duplicate": False,
                "error": internal_error,
            },
        ):
            response = self.client.post(
                "/api/indexers/download/batch",
                json={"result_ids": ["opaque-result"], "target": "qb"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["summary"], {
            "total": 1,
            "succeeded": 0,
            "partial": 0,
            "review_required": 0,
            "failed": 1,
            "duplicate": 0,
        })
        self.assertEqual(set(payload["items"][0]), {
            "result_id",
            "ok",
            "request_id",
            "created",
            "target",
            "status",
            "succeeded",
            "failed",
            "duplicate",
            "error",
        })
        self.assertEqual(payload["items"][0]["error"], "下载提交失败")
        self.assertNotIn("RuntimeError", response.text)
        self.assertNotIn("magnet:", response.text)
        self.assertNotIn(".torrent", response.text)
        self.assertNotIn("/details/", response.text)
        self.assertNotIn("torrent-bytes", response.text)


if __name__ == "__main__":
    unittest.main()
