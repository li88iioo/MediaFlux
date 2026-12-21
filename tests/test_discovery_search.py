from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config as app_config
from app.repositories import discovery as discovery_repo
from app.clients.tmdb import TMDBClient
from app.discovery.models import MediaCard, ProviderUnavailable
from app.main import create_app
from tests.support import FakeHttpSession, FakeJsonResponse, InitializedWebTestCase, isolated_test_database


class FakeSearchProvider:
    def __init__(self, name, cards=None, error=None, has_more=False):
        self.name = name
        self.cards = list(cards or [])
        self.error = error
        self.has_more = has_more
        self.calls = []

    def search(self, query, page):
        self.calls.append((query, page))
        if self.error:
            raise self.error
        return self.cards, self.has_more


class DiscoverySearchUnitTests(unittest.TestCase):
    def test_shutdown_defers_provider_close_until_inflight_search_finishes(self):
        from app.discovery.search import DiscoverySearchService

        started = threading.Event()
        release = threading.Event()

        class BlockingProvider(FakeSearchProvider):
            def __init__(self):
                super().__init__("tmdb")
                self.closed = False

            def search(self, query, page):
                started.set()
                release.wait(timeout=2)
                return [], False

            def close(self):
                self.closed = True

        provider = BlockingProvider()
        service = DiscoverySearchService(providers={"tmdb": provider})
        result_holder = []
        thread = threading.Thread(
            target=lambda: result_holder.append(
                service.search("测试", 1, ["tmdb"], timeout_seconds=0.01)
            )
        )
        thread.start()
        self.assertTrue(started.wait(timeout=1))
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result_holder[0].errors[0]["code"], "timeout")
        service.shutdown()
        self.assertFalse(provider.closed)

        release.set()
        deadline = time.monotonic() + 1
        while not provider.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(provider.closed)

    def test_partial_submit_failure_keeps_started_future_in_lifecycle_ledger(self):
        from app.discovery.search import DiscoverySearchService

        started = threading.Event()
        release = threading.Event()

        class BlockingProvider(FakeSearchProvider):
            def __init__(self, name):
                super().__init__(name)
                self.closed = False

            def search(self, query, page):
                started.set()
                release.wait(timeout=2)
                return [], False

            def close(self):
                self.closed = True

        class PartialExecutor:
            def __init__(self):
                self.delegate = ThreadPoolExecutor(max_workers=1)
                self.calls = 0

            def submit(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("submit failed")
                return self.delegate.submit(*args, **kwargs)

        first = BlockingProvider("tmdb")
        second = BlockingProvider("douban")
        executor = PartialExecutor()
        service = DiscoverySearchService(
            providers={"tmdb": first, "douban": second}, executor=cast(ThreadPoolExecutor, executor),
        )
        try:
            with self.assertRaisesRegex(RuntimeError, "submit failed"):
                service.search("测试", 1, ["tmdb", "douban"])
            self.assertTrue(started.wait(timeout=1))
            service.shutdown()
            self.assertFalse(first.closed)
            self.assertFalse(second.closed)
            release.set()
            deadline = time.monotonic() + 1
            while not first.closed and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(first.closed)
            self.assertTrue(second.closed)
        finally:
            release.set()
            executor.delegate.shutdown(wait=True)

    def test_provider_close_failure_is_retried_without_reclosing_successes(self):
        from app.discovery.search import DiscoverySearchService

        class Provider(FakeSearchProvider):
            def __init__(self, name, fail_once=False):
                super().__init__(name)
                self.fail_once = fail_once
                self.close_calls = 0

            def close(self):
                self.close_calls += 1
                if self.fail_once and self.close_calls == 1:
                    raise RuntimeError("close failed")

        first = Provider("tmdb", fail_once=True)
        second = Provider("douban")
        service = DiscoverySearchService(providers={"tmdb": first, "douban": second})

        self.assertFalse(service.shutdown())
        self.assertEqual((first.close_calls, second.close_calls), (1, 1))
        self.assertTrue(service.shutdown())
        self.assertEqual((first.close_calls, second.close_calls), (2, 1))

    def test_global_search_service_handle_is_retained_until_close_retry_succeeds(self):
        from app.discovery import search

        class Provider(FakeSearchProvider):
            def __init__(self):
                super().__init__("tmdb")
                self.close_calls = 0

            def close(self):
                self.close_calls += 1
                if self.close_calls == 1:
                    raise RuntimeError("close failed")

        search.shutdown_discovery_search_service()
        provider = Provider()
        service = search.DiscoverySearchService(providers={"tmdb": provider})
        search._search_service = service
        try:
            self.assertFalse(search.shutdown_discovery_search_service())
            self.assertIs(search._search_service, service)
            self.assertTrue(search.shutdown_discovery_search_service())
            self.assertIsNone(search._search_service)
            self.assertEqual(provider.close_calls, 2)
        finally:
            if search._search_service is service:
                provider.close_calls = max(provider.close_calls, 1)
                search.shutdown_discovery_search_service()

    def test_tmdb_search_maps_movie_and_tv_and_ignores_people(self):
        from app.discovery.search import TMDBSearchProvider

        class Client:
            def get(self, path, params):
                self.call = (path, params)
                return {
                    "page": 2,
                    "total_pages": 4,
                    "results": [
                        {"id": 1, "media_type": "movie", "title": "电影", "release_date": "2024-01-01", "poster_path": "/m.jpg"},
                        {"id": 2, "media_type": "tv", "name": "剧集", "first_air_date": "2023-02-03", "poster_path": "/t.jpg"},
                        {"id": 3, "media_type": "person", "name": "演员"},
                    ],
                }

        client = Client()
        cards, has_more = TMDBSearchProvider(client=cast(TMDBClient, client)).search("测试", 2)
        self.assertEqual(client.call, ("/search/multi", {"query": "测试", "page": 2, "include_adult": "false"}))
        self.assertEqual([(card.provider, card.media_type, card.title) for card in cards], [
            ("tmdb", "movie", "电影"), ("tmdb", "tv", "剧集")
        ])
        self.assertTrue(has_more)

    def test_douban_search_uses_fixed_suggestion_endpoint(self):
        from app.discovery.search import DoubanSearchProvider

        session = FakeHttpSession([FakeJsonResponse([
            {"id": "1292052", "title": "肖申克的救赎", "type": "movie", "year": "1994", "img": "https://img1.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg"},
        ])])
        cards, has_more = DoubanSearchProvider(session=session).search("肖申克", 1)
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("GET", "https://movie.douban.com/j/subject_suggest"))
        self.assertEqual(kwargs["params"], {"q": "肖申克"})
        self.assertEqual(cards[0].stable_id, "douban:movie:1292052")
        self.assertEqual(cards[0].poster_key, "img1.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg")
        self.assertFalse(has_more)

    def test_douban_search_uses_configured_dbcl2_cookie(self):
        from app.discovery.search import DoubanSearchProvider

        session = FakeHttpSession([FakeJsonResponse([])])
        with patch(
            "app.discovery.search.app_config.get",
            side_effect=lambda key, default="": (
                'bid=ignored; dbcl2="123456789:test-value"; ck=ignored'
                if key == "DOUBAN_DBCL2" else default
            ),
        ):
            DoubanSearchProvider(session=session).search("测试", 1)

        _method, _url, kwargs = session.calls[0]
        self.assertEqual(kwargs["headers"]["Cookie"], "dbcl2=123456789:test-value")

    def test_douban_suggestion_uses_public_detail_only_for_unresolved_type(self):
        from app.clients.douban_public import DoubanPublicClient
        from app.discovery.search import DoubanSearchProvider
        from tests.test_douban_public_client import FakeResponse, FakeSession

        suggestions = FakeHttpSession([FakeJsonResponse([
            {"id": "101", "title": "明确剧集", "type": "movie", "episode": "12"},
            {"id": "102", "title": "待核对剧集", "type": "movie", "episode": "unknow"},
            {"id": "103", "title": "普通电影", "type": "movie"},
        ])])
        detail = FakeSession(FakeResponse(
            '<script type="application/ld+json">{"@type":"Movie","name":"待核对剧集"}</script>'
            '<div id="info"><span class="pl">集数:</span>8集</div>', content_type="text/html",
        ))
        adapter = DoubanSearchProvider(session=suggestions, detail_client=DoubanPublicClient(session=detail, min_interval=0))
        self.addCleanup(adapter.close)

        cards, _ = adapter.search("作品", 1)

        self.assertEqual([item.stable_id for item in cards], ["douban:tv:101", "douban:tv:102", "douban:movie:103"])
        self.assertEqual([call[0] for call in detail.calls], ["https://movie.douban.com/subject/102/"])

    def test_bangumi_search_posts_bounded_query(self):
        from app.discovery.search import BangumiSearchProvider

        session = FakeHttpSession([FakeJsonResponse({
            "total": 40,
            "data": [{"id": 12, "name": "Test", "name_cn": "测试动画", "date": "2025-01-01", "images": {"large": "https://lain.bgm.tv/pic/cover/l/test.jpg"}}],
        })])
        cards, has_more = BangumiSearchProvider(session=session, user_agent="MediaFlux/Test").search("测试", 2)
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("POST", "https://api.bgm.tv/v0/search/subjects"))
        self.assertEqual(kwargs["params"], {"limit": 20, "offset": 20})
        self.assertEqual(kwargs["json"], {"keyword": "测试", "sort": "match", "filter": {"type": [2]}})
        self.assertEqual(cards[0].stable_id, "bangumi:tv:12")
        self.assertTrue(has_more)

    def test_service_returns_partial_success_and_deduplicates(self):
        from app.discovery.search import DiscoverySearchService

        card = MediaCard(provider="tmdb", external_id="1", media_type="movie", title="电影")
        providers = {
            "tmdb": FakeSearchProvider("tmdb", [card, card], has_more=True),
            "douban": FakeSearchProvider("douban", error=ProviderUnavailable("internal detail must not leak")),
        }
        result = DiscoverySearchService(providers=providers).search("电影", 1, ["tmdb", "douban"])
        self.assertEqual(result.items, (card,))
        self.assertEqual(result.providers_attempted, ("tmdb", "douban"))
        self.assertEqual(result.providers_succeeded, ("tmdb",))
        self.assertEqual(result.errors[0]["provider"], "douban")
        self.assertNotIn("internal detail", result.errors[0]["message"])
        self.assertTrue(result.has_more)

    def test_service_validates_query_page_and_provider_names(self):
        from app.discovery.search import DiscoverySearchService

        service = DiscoverySearchService(providers={"tmdb": FakeSearchProvider("tmdb")})
        for query in ("", " ", "x" * 121, "bad\nquery"):
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    service.search(query, 1, None)
        with self.assertRaises(ValueError):
            service.search("movie", 101, None)
        with self.assertRaises(ValueError):
            service.search("movie", 1, ["unknown"])

    def test_service_returns_after_total_timeout_and_marks_slow_provider(self):
        import time

        from app.discovery.search import DiscoverySearchService

        class SlowProvider(FakeSearchProvider):
            def search(self, query, page):
                time.sleep(0.2)
                return super().search(query, page)

        service = DiscoverySearchService(
            providers={"tmdb": SlowProvider("tmdb")},
        )
        started = time.monotonic()
        result = service.search("测试", 1, ["tmdb"], timeout_seconds=0.05)
        elapsed = time.monotonic() - started
        service.shutdown()

        self.assertLess(elapsed, 0.15)
        self.assertEqual(result.providers_succeeded, ())
        self.assertEqual(result.errors[0]["code"], "timeout")

    def test_discovery_douban_switch_gates_only_discovery_entries(self):
        from app import sdk
        from app.discovery.ratings import lookup_rating
        from app.discovery.search import DiscoverySearchService, discovery_provider_names
        from app.modules.global_search import _discovery_section

        providers = {
            "tmdb": FakeSearchProvider("tmdb", []),
            "douban": FakeSearchProvider("douban", [
                MediaCard(provider="douban", external_id="1", media_type="movie", title="电影", rating=8.0)
            ]),
            "bangumi": FakeSearchProvider("bangumi", []),
        }
        douban = providers["douban"]
        service = DiscoverySearchService(providers=providers)
        targets = (
            "app.discovery.search.get_discovery_search_service",
            "app.modules.global_search.get_discovery_search_service",
            "app.discovery.ratings.get_discovery_search_service",
        )
        try:
            with isolated_test_database(), \
                    patch.dict(os.environ, {"DISCOVERY_ENABLED": "1", "DISCOVERY_DOUBAN_ENABLED": "0"}), \
                    patch(targets[0], return_value=service), patch(targets[1], return_value=service), \
                    patch(targets[2], return_value=service):
                self.assertEqual(list(sdk.media.search("电影")["providers_attempted"]), ["tmdb", "douban", "bangumi"])
                direct = sdk.media.search("电影", providers=["Douban"])
                self.assertEqual([item["external_id"] for item in direct["items"]], ["1"])
                self.assertEqual(douban.calls, [("电影", 1)] * 2)
                _discovery_section("电影")
                self.assertEqual(douban.calls, [("电影", 1)] * 2, "页面搜索必须隐藏豆瓣")
                self.assertEqual(discovery_provider_names(["tmdb", "Douban"]), ["tmdb"])
                with self.assertRaisesRegex(ValueError, "隐藏"):
                    discovery_provider_names(["douban"])
                rating = lookup_rating("电影", allow_web_fallback=False)
                self.assertTrue(rating["ok"])
                self.assertEqual(rating["data"]["rating"], 8.0)
                # 共享执行层不读取用途开关：整理辅助识别显式选择豆瓣仍会真实请求。
                service.search("电影", 1, ["douban"])
                self.assertEqual(douban.calls, [("电影", 1)] * 4)
            with patch.dict(os.environ, {"DISCOVERY_DOUBAN_ENABLED": "1"}):
                self.assertIsNone(discovery_provider_names())
                self.assertEqual(discovery_provider_names(["douban"]), ["douban"])
        finally:
            service.shutdown()

    def test_global_service_is_reused_and_shutdown_closes_provider_sessions(self):
        from app.discovery.search import (
            get_discovery_search_service,
            shutdown_discovery_search_service,
        )

        shutdown_discovery_search_service()
        first = get_discovery_search_service()
        second = get_discovery_search_service()
        self.assertIs(first, second)
        sessions = [
            getattr(provider, "session", None)
            or getattr(getattr(provider, "client", None), "session", None)
            for provider in first.providers.values()
        ]
        with patch.object(first._executor, "shutdown", wraps=first._executor.shutdown) as shutdown:
            shutdown_discovery_search_service()
            shutdown.assert_called_once()
        self.assertTrue(all(getattr(session, "close", None) for session in sessions if session is not None))
        replacement = get_discovery_search_service()
        self.assertIsNot(replacement, first)
        shutdown_discovery_search_service()

    def test_query_rejects_unicode_format_controls(self):
        from app.discovery.search import DiscoverySearchService

        service = DiscoverySearchService(providers={"tmdb": FakeSearchProvider("tmdb")})
        try:
            for query in ("电影\u200b名称", "电影\u202e名称", "电影\u0085名称"):
                with self.subTest(query=query):
                    with self.assertRaises(ValueError):
                        service.search(query, 1, None)
        finally:
            service.shutdown()

    def test_tmdb_client_does_not_follow_redirects(self):
        from app.clients.tmdb import TMDBClient
        from app.discovery.models import ProviderInvalidResponse

        session = FakeHttpSession([FakeJsonResponse({}, status_code=302)])
        client = TMDBClient(api_key="key", session=session, retries=2)
        with self.assertRaises(ProviderInvalidResponse) as raised:
            client.get("/search/movie", {"query": "电影"})
        self.assertEqual(len(session.calls), 1)
        self.assertIs(session.calls[0][2]["allow_redirects"], False)
        self.assertEqual(raised.exception.retry_after, 0)


class FakeSearchService:
    def search(self, query, page, providers):
        from app.discovery.search import DiscoverySearchResult
        return DiscoverySearchResult(
            query=query,
            page=page,
            items=(MediaCard(provider="tmdb", external_id="550", media_type="movie", title="Fight Club", poster_key="poster.jpg"),),
            has_more=True,
            providers_attempted=tuple(providers or ("tmdb", "douban", "bangumi")),
            providers_succeeded=("tmdb",),
            errors=({"provider": "douban", "code": "unavailable", "message": "数据源暂不可用", "retry_after": 0},),
        )


class DiscoverySearchAPITests(InitializedWebTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env_patch = patch.object(app_config, "ENV_FILE", Path(self.temp.name) / "user.env")
        self.env_patch.start()
        self.cache_patch = patch.object(app_config, "_cache", {})
        self.cache_patch.start()
        self.os_patch = patch.dict(
            os.environ,
            {
                "MEDIAFLUX_INITIALIZED": "1",
                "DISCOVERY_ENABLED": "1",
                "WEB_SECRET_KEY": "search-test-secret",
                "ENV_WEB_PASSPORT": "admin",
                "ENV_WEB_PASSWORD": "123456",
            },
            clear=False,
        )
        self.os_patch.start()
        from contextlib import ExitStack

        from tests.support import initialized_web_runtime
        self._installed_runtime = ExitStack()
        self.addCleanup(self._installed_runtime.close)
        self._installed_runtime.enter_context(initialized_web_runtime())
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        self._installed_runtime.close()
        self.os_patch.stop()
        self.cache_patch.stop()
        self.env_patch.stop()
        self.temp.cleanup()

    @staticmethod
    def _csrf(response):
        import re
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

    def test_search_api_requires_login_and_returns_signed_poster(self):
        self.assertEqual(self.client.get("/api/discovery/search?q=Fight").status_code, 401)
        self.authenticate()
        with patch("app.routes.discovery_api.get_discovery_search_service", return_value=FakeSearchService()):
            response = self.client.get("/api/discovery/search?q=Fight&page=2&providers=tmdb,douban")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["query"], "Fight")
        self.assertEqual(payload["page"], 2)
        self.assertTrue(payload["has_more"])
        self.assertEqual(payload["items"][0]["stable_id"], "tmdb:movie:550")
        self.assertTrue(payload["items"][0]["poster_url"].startswith("/discovery-poster/tmdb/"))
        self.assertNotIn("poster_key", payload["items"][0])
        self.assertEqual(payload["errors"][0]["code"], "unavailable")

    def test_search_api_keeps_discovery_douban_switch_with_real_service(self):
        from app.discovery.search import DiscoverySearchService

        douban = FakeSearchProvider("douban", [MediaCard(provider="douban", external_id="1", media_type="movie", title="电影")])
        tmdb = FakeSearchProvider("tmdb", [])
        service = DiscoverySearchService(providers={"tmdb": tmdb, "douban": douban, "bangumi": FakeSearchProvider("bangumi", [])})
        self.authenticate()
        try:
            with patch.dict(os.environ, {"DISCOVERY_DOUBAN_ENABLED": "0"}), \
                    patch("app.routes.discovery_api.get_discovery_search_service", return_value=service):
                rejected = self.client.get("/api/discovery/search?q=电影&providers=douban")
                default = self.client.get("/api/discovery/search?q=电影")
        finally:
            service.shutdown()
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("隐藏", rejected.json()["error"])
        self.assertEqual(default.status_code, 200)
        self.assertEqual(default.json()["providers_attempted"], ["tmdb", "bangumi"])
        self.assertEqual(douban.calls, [])
        self.assertEqual(tmdb.calls, [("电影", 1)])

    def test_search_api_rejects_oversized_provider_parameter(self):
        self.authenticate()
        response = self.client.get("/api/discovery/search", params={"q": "Fight", "providers": "tmdb," * 40})
        self.assertEqual(response.status_code, 400)

    def test_search_api_projects_watchlist_once_for_all_media_identities(self):
        from app import sdk
        from app.discovery.search import DiscoverySearchService

        self.authenticate()
        discovery_repo.add_media_watchlist("tmdb", "550", "movie", "已收藏电影")
        discovery_repo.add_media_watchlist("douban", "7", "movie", "已收藏豆瓣电影")
        cards = (
            MediaCard("tmdb", "550", "movie", "已收藏电影"),
            MediaCard("tmdb", "550", "tv", "同 ID 剧集"),
            MediaCard("douban", "550", "movie", "同 ID 豆瓣电影"),
            MediaCard("douban", "7", "movie", "已收藏豆瓣电影"),
        )
        service = DiscoverySearchService(providers={
            "tmdb": FakeSearchProvider("tmdb", cards=cards[:2]),
            "douban": FakeSearchProvider("douban", cards=cards[2:]),
        })
        self.addCleanup(service.shutdown)
        with patch("app.routes.discovery_api.get_discovery_search_service", return_value=service):
            with patch(
                "app.repositories.discovery.list_media_watchlist_keys",
                wraps=discovery_repo.list_media_watchlist_keys,
            ) as lookup:
                response = self.client.get("/api/discovery/search?q=电影&providers=tmdb,douban")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                [item["state"] for item in response.json()["items"]],
                ["watchlisted", "none", "none", "watchlisted"],
            )
            lookup.assert_called_once_with([
                (card.provider, card.external_id, card.media_type) for card in cards
            ])
            with patch("app.discovery.search.get_discovery_search_service", return_value=service):
                native = sdk.media.search("电影", providers=["tmdb", "douban"])
            self.assertEqual([item["state"] for item in native["items"]], ["watchlisted", "none", "none", "watchlisted"])
            discovery_repo.delete_media_watchlist("tmdb", "550", "movie")
            refreshed = self.client.get("/api/discovery/search?q=电影&providers=tmdb,douban")
            self.assertEqual(refreshed.json()["items"][0]["state"], "none")
            self.assertTrue(all(card.state == "none" for card in cards))

    def test_recorded_douban_series_repairs_existing_watchlist_without_duplicate(self):
        import json

        from app.discovery.search import DiscoverySearchService, DoubanSearchProvider
        from app.discovery.service import DiscoveryService
        from app.discovery.watchlist_reads import read_watchlist_updates

        self.authenticate()
        records = json.loads((Path(__file__).parent / "fixtures/calendar/metadata/douban-suggest-langyabang.json").read_text())
        records.append({"type": "movie", "title": "电影对照", "year": "2005", "id": "200500"})
        session = FakeHttpSession([FakeJsonResponse(records)])
        with isolated_test_database(), patch(
            "app.clients.douban_public.DoubanPublicClient.subject_media_type", return_value="",
        ) as subject_type:
            original = discovery_repo.add_media_watchlist("douban", "25754848", "movie", "旧收藏", "2015")
            discovery_repo.add_media_watchlist("douban", "26665065", "movie", "旧重复收藏", "2017")
            canonical = discovery_repo.add_media_watchlist("douban", "26665065", "tv", "剧集收藏", "2017")
            movie = discovery_repo.add_media_watchlist("douban", "200500", "movie", "电影对照", "2005")
            assert original is not None and canonical is not None and movie is not None
            service = DiscoverySearchService(providers={"douban": DoubanSearchProvider(session=session)})
            try:
                with patch("app.routes.discovery_api.get_discovery_search_service", return_value=service):
                    response = self.client.get("/api/discovery/search", params={"q": "琅琊榜", "providers": "douban"})
                self.assertEqual(response.status_code, 200, response.text)
                items = response.json()["items"]
                self.assertEqual([(item["external_id"], item["media_type"], item["state"]) for item in items], [
                    ("25754848", "tv", "watchlisted"), ("26665065", "tv", "watchlisted"),
                    ("200500", "movie", "watchlisted"),
                ])
                self.assertEqual(DiscoveryService.list_watchlist()["total"], 3)
                subject_type.assert_called_once_with("35627583")
                with patch("app.discovery.watchlist_reads.TMDBClient", side_effect=AssertionError("未经映射不得请求 TMDB")):
                    followups = read_watchlist_updates("airing", [original, canonical, movie], limit=16,
                                                       before_number=None, as_of="2026-12-08", library_name="")["data"]
                self.assertEqual([(row["id"], row["status"]) for row in followups["items"]], [
                    (original, "mapping_required"), (canonical, "mapping_required"), (movie, "outside_scope"),
                ])
            finally:
                service.shutdown()

    def test_search_api_keeps_source_outcomes_for_failure_partial_and_zero_results(self):
        from app.discovery.search import DiscoverySearchService

        self.authenticate()
        for failing in (("tmdb", "douban"), ("douban",), ()):
            with self.subTest(failing=failing):
                service = DiscoverySearchService(providers={
                    name: FakeSearchProvider(
                        name, error=ProviderUnavailable("数据源暂不可用") if name in failing else None,
                    ) for name in ("tmdb", "douban")
                })
                try:
                    with patch("app.routes.discovery_api.get_discovery_search_service", return_value=service):
                        response = self.client.get("/api/discovery/search?q=电影&providers=tmdb,douban")
                finally:
                    service.shutdown()
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["items"], [])
                self.assertFalse(payload["has_more"])
                self.assertEqual(payload["providers_attempted"], ["tmdb", "douban"])
                self.assertEqual(payload["providers_succeeded"], [
                    name for name in ("tmdb", "douban") if name not in failing
                ])
                self.assertEqual([error["provider"] for error in payload["errors"]], list(failing))
                self.assertNotIn("partial", payload)

    def test_douban_detail_rate_limit_preserves_verified_cards_and_a_partial_receipt(self):
        import json

        from app import sdk
        from app.clients.douban_public import DoubanPublicClient
        from app.discovery.search import DiscoverySearchService, DoubanSearchProvider
        from tests.test_douban_public_client import FakeResponse, FakeSession

        self.authenticate()
        samples = json.loads((Path(__file__).parent / "fixtures/calendar/metadata/douban-suggest-langyabang.json").read_text())
        for limited in (False, True):
            with self.subTest(limited=limited), isolated_test_database():
                detail_responses = [
                    FakeResponse(status_code=429, headers={"Retry-After": "120"})
                    if limited else FakeResponse(
                        '<script type="application/ld+json">{"@type":"TVSeries","name":"剧集"}</script>',
                        content_type="text/html",
                    )
                    for _ in range(2)
                ]
                details = FakeSession(*detail_responses)
                provider = DoubanSearchProvider(
                    session=FakeHttpSession([FakeJsonResponse(samples), FakeJsonResponse(samples)]),
                    detail_client=DoubanPublicClient(session=details, min_interval=0),
                )
                service = DiscoverySearchService(providers={"douban": provider})
                try:
                    with patch("app.routes.discovery_api.get_discovery_search_service", return_value=service), \
                            patch("app.discovery.search.get_discovery_search_service", return_value=service):
                        response = self.client.get("/api/discovery/search?q=琅琊榜&providers=douban")
                        native = sdk.media.search("琅琊榜", providers=["douban"])
                    self.assertEqual(response.status_code, 200, response.text)
                    expected_ids = [row["id"] for row in (samples[:-1] if limited else samples)]
                    for result in (response.json(), native):
                        self.assertEqual([item["external_id"] for item in result["items"]], expected_ids)
                        self.assertEqual(list(result["providers_succeeded"]), ["douban"])
                        errors = list(result["errors"])
                        if limited:
                            self.assertEqual(len(errors), 1)
                            self.assertEqual({key: errors[0][key] for key in ("provider", "code", "retry_after", "affected_items")},
                                             {"provider": "douban", "code": "rate_limited", "retry_after": 120, "affected_items": 1})
                        else:
                            self.assertEqual(errors, [])
                        self.assertFalse(result["has_more"])
                    self.assertIs(native["partial"], limited)
                    self.assertEqual(native["status"], "partial" if limited else "success")
                    detail_url = f"https://movie.douban.com/subject/{samples[-1]['id']}/"
                    self.assertEqual([url for url, _ in details.calls], [detail_url] * 2)
                finally:
                    service.shutdown()

    def test_search_api_rejects_unknown_query_parameters(self):
        self.authenticate()
        response = self.client.get("/api/discovery/search?q=Fight&debug=1")
        self.assertEqual(response.status_code, 400)
        self.assertIn("未知查询参数", response.json()["error"])


if __name__ == "__main__":
    unittest.main()
