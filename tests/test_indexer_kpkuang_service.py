from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from app.indexers.errors import KPKUANG_COPY_MESSAGE
from app.indexers.models import IndexerMediaSearchRequest, indexer_site_status
from app.indexers.providers.base import magnet_infohash, report_page
from app.indexers.providers.kpkuang import KPkuangAdapter
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService, search_site_statuses
from tests.test_indexer_kpkuang import (
    API,
    COPY_SCRIPT_SHA256,
    COPY_SCRIPT_URL,
    FakeHttp,
    api,
    candidate,
    detail_html,
    detail_url,
    down_url,
    download_html,
    magnet,
    response,
)


class KPkuangServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        script_hash = patch("app.indexers.providers.kpkuang._COPY_SCRIPT_SHA256", COPY_SCRIPT_SHA256)
        script_hash.start()
        self.addCleanup(script_hash.stop)
        self.now = datetime(2026, 10, 14, tzinfo=UTC)
        self.store = IndexerResultStore(clock=lambda: self.now)
        # 只移除站点请求间隔；HTTP、预检、解析、查询计划仍走真实实现。
        interval = patch("app.indexers.providers.kpkuang._SEARCH_INTERVAL_SECONDS", 0)
        interval.start()
        self.addCleanup(interval.stop)

    def service(self, http, **kwargs):
        service = IndexerService(
            registry=IndexerRegistry({"kpkuang": KPkuangAdapter(http=http)}),
            result_store=self.store,
            clock=lambda: self.now,
            site_timeout_seconds=20,
            total_timeout_seconds=30,
            **kwargs,
        )
        self.addAsyncCleanup(service.aclose)
        return service

    async def test_detail_verification_evidence_survives_aggregation_and_stops_aliases(self):
        http = FakeHttp({
            API: response(API, api([candidate(id, "三体", 2023) for id in (80, 81)])),
            detail_url(80): response(detail_url(80), "<title>Just a moment</title>"),
        })
        service = self.service(http)
        request = IndexerMediaSearchRequest.create(title="三体", aliases=["Three Body"], year=2023)

        result = await service.search_media(request, scope="agent")

        self.assertEqual(result.items, [])
        self.assertTrue(result.partial)
        self.assertFalse(result.site_page_states["kpkuang"].coverage_complete)
        self.assertEqual([(error.code, error.message) for error in result.errors], [
            ("challenge_required", "作品详情或资源页出现疑似访问验证特征，本次未完成资源核验"),
        ])

        cooled = await service.search_media(request, scope="agent")
        status, = search_site_statuses(service, cooled)
        self.assertEqual((status["code"], status["attempts"], status["retryable"]), ("challenge_required", 0, False))
        self.assertIn("本次未发起请求", status["message"])
        self.assertEqual(http.calls, [API, detail_url(80)])

    async def test_candidate_limit_keeps_coverage_warning_through_merge_and_cache(self):
        for found in (True, False):
            with self.subTest(found=found):
                routes = {API: response(API, api([candidate(i, "Example Show", 2023) for i in range(1, 5)]))}
                for i in range(1, 4):
                    routes[detail_url(i)] = response(detail_url(i), detail_html(i))
                    rows = [("Example Show 1080p", magnet(f"{i:040x}"))] if found else []
                    routes[down_url(i)] = response(down_url(i), download_html(i, rows))
                http = FakeHttp(routes)
                service = self.service(http, max_results_per_site=100)
                result = await service.search("Example Show", scope="agent")
                self.assertTrue(result.complete)  # 本轮结束，不等于检索已穷尽。
                self.assertTrue(result.partial)
                self.assertEqual(result.sites_succeeded, ("kpkuang",))
                self.assertEqual(len(result.items), 3 if found else 0)
                self.assertEqual([e.code for e in result.errors], ["coverage_limited"])
                self.assertIn("3/4", result.errors[0].message)
                self.assertEqual(indexer_site_status(result, "kpkuang", len(result.items)), "partial")
                self.assertNotIn(detail_url(4), http.calls)
                self.assertNotIn("kpkuang", service._breaker_states)
                if found:
                    calls = list(http.calls)
                    cached = await service.search("Example Show", scope="agent")
                    self.assertTrue(cached.cached)
                    self.assertTrue(cached.partial)
                    self.assertTrue(cached.complete)
                    self.assertEqual(cached.errors, result.errors)
                    self.assertEqual(http.calls, calls)
                else:
                    self.assertFalse(service._cache)  # 未覆盖范围不能缓存成全站无结果。

    async def test_malformed_catalog_candidate_cannot_create_an_exhausted_episode_search(self):
        first = candidate(201, "Example Show S02", 2023)
        second = candidate(202, "Example Show S02", 2023)
        first_hash, second_hash = "a" * 40, "b" * 40
        request = IndexerMediaSearchRequest.create(
            title="Example Show", year=2023, media_type="tv", season=2, episode=6,
        )
        for found in (False, True):
            with self.subTest(found=found):
                routes = {
                    API: response(API, api([first, dict(second, id="")])),
                    detail_url(201): response(detail_url(201), detail_html(201, add_default=found)),
                    down_url(201): response(down_url(201), download_html(201, [
                        ("Example Show S02E06 1080p", magnet(first_hash)),
                    ])),
                    detail_url(202): response(detail_url(202), detail_html(202)),
                    down_url(202): response(down_url(202), download_html(202, [
                        ("Example Show S02E06 2160p", magnet(second_hash)),
                    ])),
                }
                http = FakeHttp(routes)
                service = self.service(http)
                result = await service.search_media(request, scope="agent")
                status, = search_site_statuses(service, result)
                first_calls = list(http.calls)
                routes[API] = response(API, api([first, second]))
                repeated = await service.search_media(request, scope="agent")

                self.assertEqual((result.partial, result.site_page_states["kpkuang"].coverage_complete, repeated.cached),
                                 (True, False, found))
                self.assertEqual((status["status"], status["code"], status["retryable"]),
                                 ("partial" if found else "error", "invalid_response", True))
                self.assertEqual([magnet_infohash(item.magnet) for item in result.items], [first_hash] if found else [])
                self.assertEqual(first_calls, [API, detail_url(201), *([down_url(201)] if found else [])])
                self.assertEqual(repeated.partial, found)
                self.assertEqual(repeated.site_page_states["kpkuang"].coverage_complete, not found)
                self.assertEqual([magnet_infohash(item.magnet) for item in repeated.items],
                                 [first_hash if found else second_hash])
                self.assertIn("episode_exact", repeated.items[0].match_reasons)
                self.assertEqual(http.calls.count(API), 1 if found else 2)

    async def test_bad_magnet_keeps_verified_results_and_public_partial_status(self):
        id = 95
        infohash = "a" * 40
        http = FakeHttp({
            API: response(API, api([candidate(id, "三体", 2023)])),
            detail_url(id): response(detail_url(id), detail_html(id)),
            down_url(id): response(down_url(id), download_html(id, [
                ("损坏的下载链接", "magnet:?xt=urn:btih:short"),
                ("三体.2023.1080p", magnet(infohash)),
            ])),
        })
        service = self.service(http)
        result = await service.search("三体", scope="agent")

        item, = result.items
        self.assertEqual(magnet_infohash(item.magnet), infohash)
        assert item.result_id is not None
        self.assertEqual(magnet_infohash(self.store.get(item.result_id).magnet), infohash)
        self.assertTrue(result.complete)
        self.assertTrue(result.partial)
        self.assertEqual(result.sites_succeeded, ("kpkuang",))
        self.assertFalse(result.site_page_states["kpkuang"].coverage_complete)
        self.assertEqual([(error.site_id, error.code, error.message) for error in result.errors], [
            ("kpkuang", "invalid_response", KPKUANG_COPY_MESSAGE),
        ])
        self.assertEqual(indexer_site_status(result, "kpkuang", len(result.items)), "partial")
        status, = search_site_statuses(service, result)
        self.assertEqual((status["status"], status["code"]), ("partial", "invalid_response"))
        self.assertIn(KPKUANG_COPY_MESSAGE, status["message"])
        self.assertEqual(http.calls, [API, detail_url(id), down_url(id)])
        self.assertEqual(http.script_calls, [COPY_SCRIPT_URL])

    async def test_short_query_tries_valid_alias_without_http_or_breaker_failure(self):
        infohash = "a" * 40
        for found in (False, True):
            with self.subTest(found=found):
                queries = []

                def search_response(_url, kwargs, *, queries=queries, found=found):
                    queries.append(kwargs["params"]["kw"])
                    return response(API, api([candidate(1917, "一九一七", 2019)] if found else []))

                http = FakeHttp({
                    API: search_response,
                    detail_url(1917): response(detail_url(1917), detail_html(1917)),
                    down_url(1917): response(
                        down_url(1917), download_html(1917, [("一九一七 (2019) 1080p", magnet(infohash))])
                    ),
                })
                service = self.service(http, breaker_failure_threshold=1)
                result = await service.search_media(
                    IndexerMediaSearchRequest.create(
                        title="1917", aliases=["一九一七"], year=2019, media_type="movie"
                    ),
                    scope="agent",
                )

                self.assertEqual(queries, ["一九一七"])
                self.assertEqual(http.calls.count(API), 1)
                self.assertEqual([magnet_infohash(item.magnet) for item in result.items], [infohash] if found else [])
                self.assertEqual(result.site_queries, {"kpkuang": "一九一七"})
                self.assertEqual(result.site_attempt_counts, {"kpkuang": 2})
                self.assertEqual(result.sites_succeeded, ("kpkuang",))
                self.assertFalse(result.errors)
                self.assertFalse(result.partial)
                self.assertTrue(result.complete)
                self.assertNotIn("kpkuang", service._breaker_states)

    async def test_rejected_query_without_alias_is_explicit_and_never_cools_site(self):
        http = FakeHttp({})
        service = self.service(http, breaker_failure_threshold=1)
        for title in ("1917", "1917", "Dune", "三"):
            with self.subTest(title=title):
                result = await service.search_media(
                    IndexerMediaSearchRequest.create(title=title), scope="agent"
                )
                self.assertEqual(result.items, [])
                self.assertEqual([(error.site_id, error.code) for error in result.errors], [("kpkuang", "query_rejected")])
                self.assertTrue(result.errors[0].message)
                self.assertEqual(result.sites_succeeded, ())
                self.assertTrue(result.partial)
                self.assertFalse(result.cached)
                self.assertEqual(result.site_attempt_counts, {"kpkuang": 1})
                self.assertEqual(http.calls, [])
                self.assertNotIn("kpkuang", service._breaker_states)
                self.assertFalse(service._cache)

    async def test_real_http_failure_accumulates_breaker_but_rejection_does_not(self):
        for upstream, code in (
            (TimeoutError("fixture timeout"), "timeout"),
            (OSError("fixture connection failure"), "unavailable"),
            (response(API, "upstream failure", status=503), "unavailable"),
        ):
            with self.subTest(code=code, upstream=type(upstream).__name__):
                queries = []

                def failed_search(_url, kwargs, *, queries=queries, upstream=upstream):
                    queries.append(kwargs["params"]["kw"])
                    return upstream

                http = FakeHttp({API: failed_search})
                service = self.service(http, breaker_failure_threshold=2)
                request = IndexerMediaSearchRequest.create(title="1917", aliases=["一九一七"])
                first = await service.search_media(request, scope="agent")
                self.assertEqual([error.code for error in first.errors], [code])
                self.assertEqual(service._breaker_states["kpkuang"].failures, 1)
                self.assertIsNone(service._breaker_states["kpkuang"].open_until)

                rejected = await service.search_media(
                    IndexerMediaSearchRequest.create(title="1917"), scope="agent"
                )
                self.assertEqual([error.code for error in rejected.errors], ["query_rejected"])
                self.assertEqual(service._breaker_states["kpkuang"].failures, 1)
                self.assertEqual(queries, ["一九一七"])

                second = await service.search_media(request, scope="agent")
                self.assertEqual([error.code for error in second.errors], [code])
                self.assertEqual(service._breaker_states["kpkuang"].failures, 2)
                open_until = service._breaker_states["kpkuang"].open_until
                assert open_until is not None
                self.assertGreater(open_until, self.now)
                blocked = await service.search_media(request, scope="agent")
                self.assertEqual([error.code for error in blocked.errors], ["unavailable"])
                self.assertEqual(blocked.site_attempt_counts, {"kpkuang": 0})
                self.assertEqual(queries, ["一九一七", "一九一七"])
                self.assertEqual(http.calls, [API, API])

    async def test_explicit_second_season_beats_original_year_catalog(self):
        infohash = "b" * 40
        target = candidate(202, "Example Show S02", 2026, score=1)
        request = IndexerMediaSearchRequest.create(
            title="Example Show", year=2023, media_type="tv", season=2, episode=12,
        )
        for catalog in ([candidate(201, "Example Show", 2023, score=100), target,
                         candidate(203, "Example Show S01", 2023, score=100)], [target]):
            with self.subTest(candidates=len(catalog)):
                http = FakeHttp({
                    API: response(API, api(catalog)),
                    detail_url(202): response(detail_url(202), detail_html(202)),
                    down_url(202): response(
                        down_url(202), download_html(202, [("Example Show S02E12.1080p", magnet(infohash))]),
                    ),
                })
                service = self.service(http)
                result = await service.search_media(request, scope="agent")

                self.assertEqual([magnet_infohash(item.magnet) for item in result.items], [infohash])
                self.assertIn("episode_exact", result.items[0].match_reasons)
                self.assertEqual(http.calls, [API, detail_url(202), down_url(202)])
                self.assertTrue(result.complete)
                self.assertEqual(result.sites_succeeded, ("kpkuang",))
                status, = search_site_statuses(service, result)
                if len(catalog) > 1:
                    self.assertTrue(result.partial)
                    self.assertFalse(result.site_page_states["kpkuang"].coverage_complete)
                    self.assertEqual((status["status"], status["code"], status["retryable"]),
                                     ("partial", "coverage_limited", False))
                    self.assertEqual([error.code for error in result.errors], ["coverage_limited"])
                    self.assertIn("1/3", result.errors[0].message)
                else:
                    self.assertFalse(result.partial)
                    self.assertTrue(result.site_page_states["kpkuang"].coverage_complete)
                    self.assertEqual((status["status"], status["code"]), ("success", None))
                    self.assertFalse(result.errors)

    async def test_movie_first_season_and_unmarked_catalog_keep_strict_year_filter(self):
        for media_type, season, episode, catalog_title in (
            ("movie", None, None, "Example Show S02"),
            ("tv", 1, 1, "Example Show S01"),
            ("tv", 2, 12, "Example Show"),
            ("tv", None, None, "Example Show S02"),
        ):
            with self.subTest(media_type=media_type, season=season, catalog_title=catalog_title):
                http = FakeHttp({API: response(API, api([candidate(301, catalog_title, 2026)]))})
                result = await self.service(http).search_media(
                    IndexerMediaSearchRequest.create(
                        title="Example Show", year=2023, media_type=media_type,
                        season=season, episode=episode,
                    ),
                    scope="agent",
                )
                self.assertEqual(result.items, [])
                self.assertEqual(http.calls, [API])
                self.assertFalse(result.errors)
                self.assertFalse(result.partial)
                self.assertTrue(result.complete)

    async def test_caller_timeout_during_alias_keeps_bare_exact_episode_and_no_complete_cache(self):
        infohash = "c" * 40
        alias_started = asyncio.Event()
        alias_cancelled = asyncio.Event()
        partial_arrived = asyncio.Event()
        frames = []
        queries = []

        async def search_response(_url, kwargs):
            query = kwargs["params"]["kw"]
            queries.append(query)
            if query == "Alternate Show":
                alias_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    alias_cancelled.set()
            return response(API, api([
                candidate(401, "Example Show S01", 2023),
                candidate(402, "Example Show S01", 2023),
            ]))

        http = FakeHttp({
            API: search_response,
            detail_url(401): response(detail_url(401), detail_html(401)),
            down_url(401): response(
                down_url(401), download_html(401, [("S01E01.1080p", magnet(infohash))])
            ),
        })
        service = self.service(http)
        request = IndexerMediaSearchRequest.create(
            title="Example Show", aliases=["Alternate Show"], year=2023,
            media_type="tv", season=1, episode=1,
        )

        def progress(frame):
            if frame.items:
                frames.append(frame)
                partial_arrived.set()

        with patch("app.indexers.service.report_page", wraps=report_page) as published:
            owner = asyncio.create_task(service.search_media(request, scope="agent", on_progress=progress))
            try:
                await asyncio.wait_for(alias_started.wait(), timeout=2)
                # 明确验证 service 的 alias 间发布，不能只靠适配器恰好上报而通过。
                published.assert_called_once()
                site_id, page = published.call_args.args
                self.assertEqual(site_id, "kpkuang")
                self.assertFalse(page.complete)
                self.assertEqual([magnet_infohash(item.magnet) for item in page.items], [infohash])
                self.assertIn("episode_exact", page.items[0].match_reasons)
                await asyncio.wait_for(partial_arrived.wait(), timeout=2)
                self.assertFalse(frames[-1].complete)
                self.assertFalse(owner.done())

                # 等别名已阻塞、快照已发布后才启动短 caller，解析速度不影响断言。
                result = await service.search_media(request, scope="agent", timeout_seconds=0.02)
                self.assertEqual([magnet_infohash(item.magnet) for item in result.items], [infohash])
                self.assertTrue(result.partial)
                self.assertFalse(result.complete)
                self.assertFalse(result.cached)
                self.assertEqual(result.items[0].result_id, frames[-1].items[0].result_id)
                assert result.items[0].result_id is not None
                self.assertEqual(magnet_infohash(self.store.get(result.items[0].result_id).magnet), infohash)
                self.assertEqual(queries, ["Example Show", "Alternate Show"])
                self.assertNotIn(detail_url(402), http.calls)
                self.assertFalse(service._cache)
                self.assertFalse(owner.done())
                self.assertFalse(alias_cancelled.is_set())
            finally:
                owner.cancel()
                await asyncio.gather(owner, return_exceptions=True)

        self.assertTrue(alias_cancelled.is_set())
        self.assertFalse(service._cache)
        self.assertFalse(service._inflight)
        self.assertNotIn("kpkuang", service._breaker_states)

        # 未结束的快照不缓存。下一次重新请求，收尾后保留实际的候选覆盖范围。
        http.routes[down_url(401)] = response(
            down_url(401), download_html(401, [("Example Show S01E01.1080p", magnet(infohash))])
        )
        retried = await service.search_media(request, scope="agent")
        self.assertEqual(queries, ["Example Show", "Alternate Show", "Example Show"])
        self.assertFalse(retried.cached)
        self.assertTrue(retried.partial)
        self.assertTrue(retried.complete)
        self.assertFalse(retried.site_page_states["kpkuang"].coverage_complete)
        self.assertEqual([error.code for error in retried.errors], ["coverage_limited"])
        self.assertEqual([magnet_infohash(item.magnet) for item in retried.items], [infohash])
        calls = list(http.calls)
        cached = await service.search_media(request, scope="agent")
        self.assertTrue(cached.cached)
        self.assertTrue(cached.complete)
        self.assertTrue(cached.partial)
        self.assertEqual(cached.errors, retried.errors)
        self.assertEqual(http.calls, calls)


if __name__ == "__main__":
    unittest.main()
