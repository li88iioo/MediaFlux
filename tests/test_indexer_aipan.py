from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

from app.clients.http import HttpInvalidResponse, HttpResponse
from app.indexers import runtime
from app.indexers.errors import IndexerUnavailable
from app.indexers.models import IndexerMediaSearchRequest, IndexerSearchRequest
from app.indexers.providers.aipan import AipanAdapter
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService
from app.sdk import resources

AIPAN_SEARCH = "https://www.aipan.me/api/movies/search"
HASH_ONE = "0123456789abcdef0123456789abcdef01234567"
HASH_TWO = "abcdef0123456789abcdef0123456789abcdef01"


def response(url: str, body: bytes | str, *, status: int = 200, content_type: str = "application/json", headers=None):
    merged_headers = {"content-type": content_type, **(headers or {})}
    return HttpResponse(
        url=url,
        status_code=status,
        headers=merged_headers,
        body=body.encode() if isinstance(body, str) else body,
    )


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes
        self.allowed_hosts = {"www.aipan.me"}
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        route = self.routes[url]
        result = route(url, kwargs) if callable(route) else route
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result


class AipanAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_release_specs_and_appends_work_title_without_duplication(self):
        search = response(AIPAN_SEARCH, json.dumps({"movies": [
            {"id": 1, "title": "三体"},
        ]}))
        detail_url = "https://www.aipan.me/api/movies/1/magnet-links"
        magnet_one = f"magnet:?xt=urn:btih:{HASH_ONE}&dn=The.Three.Body.Problem.S01E02.1080p"
        magnet_two = f"magnet:?xt=urn:btih:{HASH_TWO}&dn=三体.S01E03.2160p"
        detail = response(detail_url, json.dumps({"items": [
            {"kind": "magnet", "name": "The Three Body Problem S01E02 1080p WEB-DL", "url": magnet_one},
            {"kind": "magnet", "name": "三体 S01E03 2160p", "url": magnet_two},
        ]}))
        adapter = AipanAdapter(http=FakeHttp({AIPAN_SEARCH: search, detail_url: detail}))

        page = await adapter.search(IndexerSearchRequest.create("三体"))

        self.assertEqual(len(page.items), 2)
        first, second = page.items
        self.assertEqual(first.title, "The Three Body Problem S01E02 1080p WEB-DL — 三体")
        self.assertIn("S01E02 1080p WEB-DL", first.title)
        self.assertEqual(second.title, "三体 S01E03 2160p")
        self.assertEqual(first.detail_url, "https://www.aipan.me/movie/1")
        self.assertEqual(first.site_id, "aipan")
        self.assertEqual(first.magnet, magnet_one)
        self.assertEqual(second.magnet, magnet_two)
        self.assertEqual(first.download_state, "ready")
        self.assertEqual(first.download_kinds, ("magnet",))
        self.assertEqual([url for url, _ in adapter.http.calls], [AIPAN_SEARCH, detail_url])

    async def test_empty_resource_list_is_not_a_broken_detail_contract(self):
        resource_url = "https://www.aipan.me/api/movies/2075/magnet-links"
        for payload in ({"items": []}, {"panLinks": [], "magnetCount": 0}, {"resources": []}):
            with self.subTest(keys=list(payload)):
                http = FakeHttp({
                    AIPAN_SEARCH: response(AIPAN_SEARCH, '{"movies":[{"id":2075,"title":"黑镜"}]}'),
                    resource_url: response(resource_url, json.dumps(payload)),
                })
                adapter = AipanAdapter(http=http)
                if "items" in payload:
                    page = await adapter.search(IndexerSearchRequest.create("黑镜"))
                    self.assertEqual(page.items, [])
                    self.assertEqual(page.errors, ())
                else:
                    with self.assertRaises(HttpInvalidResponse):
                        await adapter.search(IndexerSearchRequest.create("黑镜"))

    async def test_ignores_invalid_magnets_but_keeps_multiple_valid_hashes_per_detail(self):
        search = response(AIPAN_SEARCH, '{"movies":[{"id":2,"title":"作品"}]}')
        detail_url = "https://www.aipan.me/api/movies/2/magnet-links"
        detail = response(detail_url, json.dumps({"items": [
            {"kind": "magnet", "name": "发行一 1080p", "url": f"magnet:?xt=urn:btih:{HASH_ONE}"},
            {"kind": "magnet", "name": "发行二 720p", "url": f"magnet:?xt=urn:btih:{HASH_TWO}"},
            {"kind": "magnet", "name": "坏磁力", "url": "magnet:?xt=urn:btih:bad"},
            {"kind": "pan", "name": "网盘", "url": "https://example.invalid/share"},
        ]}))
        adapter = AipanAdapter(http=FakeHttp({AIPAN_SEARCH: search, detail_url: detail}))

        page = await adapter.search(IndexerSearchRequest.create("作品"))

        self.assertEqual([item.title for item in page.items], ["发行一 1080p — 作品", "发行二 720p — 作品"])
        self.assertEqual(len({item.detail_url for item in page.items}), 1)

    async def test_empty_search_and_unsupported_page_are_distinct_without_extra_requests(self):
        empty = response(AIPAN_SEARCH, '{"movies":[]}')
        http = FakeHttp({AIPAN_SEARCH: empty})
        adapter = AipanAdapter(http=http)

        page = await adapter.search(IndexerSearchRequest.create("不存在"))
        self.assertEqual(page.items, [])
        self.assertEqual(page.errors, ())
        self.assertFalse(page.pagination_supported)

        later = await adapter.search(IndexerSearchRequest.create("不存在", page=2))
        self.assertEqual(later.items, [])
        self.assertEqual(later.page, 2)
        self.assertEqual(len(http.calls), 1)

    async def test_malformed_json_does_not_become_empty(self):
        adapter = AipanAdapter(http=FakeHttp({
            AIPAN_SEARCH: response(AIPAN_SEARCH, "not-json"),
        }))
        with self.assertRaises(HttpInvalidResponse):
            await adapter.search(IndexerSearchRequest.create("三体"))

    async def test_partial_detail_failure_is_safe_and_total_failure_raises(self):
        search = response(AIPAN_SEARCH, '{"movies":[{"id":3,"title":"三体"},{"id":4,"title":"三体2"}]}')
        failed_url = "https://www.aipan.me/api/movies/3/magnet-links"
        good_url = "https://www.aipan.me/api/movies/4/magnet-links"
        magnet = f"magnet:?xt=urn:btih:{HASH_ONE}"
        http = FakeHttp({
            AIPAN_SEARCH: search,
            failed_url: RuntimeError("https://secret.invalid/?token=private"),
            good_url: response(good_url, json.dumps({"items": [
                {"kind": "magnet", "name": "三体2 S01E01", "url": magnet},
            ]})),
        })
        page = await AipanAdapter(http=http).search(IndexerSearchRequest.create("三体"))
        self.assertEqual(len(page.items), 1)
        self.assertEqual(len(page.errors), 1)
        self.assertEqual(page.errors[0].site_id, "aipan")
        self.assertIn("Aipan", page.errors[0].message)
        self.assertNotIn("secret.invalid", page.errors[0].message)
        self.assertNotIn("private", page.errors[0].message)

        only_one = response(AIPAN_SEARCH, '{"movies":[{"id":3,"title":"三体"}]}')
        with self.assertRaises(IndexerUnavailable):
            await AipanAdapter(http=FakeHttp({AIPAN_SEARCH: only_one, failed_url: RuntimeError("broken")})).search(
                IndexerSearchRequest.create("三体")
            )

    async def test_detail_candidates_are_capped_and_canceled_tasks_are_reaped(self):
        movies = [{"id": index, "title": f"作品{index}"} for index in range(1, 5)]
        routes: dict = {AIPAN_SEARCH: response(AIPAN_SEARCH, json.dumps({"movies": movies}))}
        started = asyncio.Event()
        release = asyncio.Event()
        tracker = {"active": 0, "max": 0}

        async def slow_detail(url, _kwargs):
            tracker["active"] += 1
            tracker["max"] = max(tracker["max"], tracker["active"])
            started.set()
            try:
                await release.wait()
                return response(url, '{"items":[]}')
            finally:
                tracker["active"] -= 1

        for index in range(1, 5):
            routes[f"https://www.aipan.me/api/movies/{index}/magnet-links"] = slow_detail
        adapter = AipanAdapter(http=FakeHttp(routes))
        task = asyncio.create_task(adapter.search(IndexerSearchRequest.create("作品")))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(tracker["active"], 0)
        self.assertLessEqual(tracker["max"], 3)


class AipanSdkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(loop)
        self.addCleanup(runtime.unbind_indexer_event_loop, loop)

    def service(self, http: FakeHttp) -> IndexerService:
        service = IndexerService(
            registry=IndexerRegistry({"aipan": AipanAdapter(http=http)}),
            result_store=IndexerResultStore(),
        )
        self.addAsyncCleanup(service.aclose)
        return service

    async def search(self, service: IndexerService, title: str = "三体", **kwargs) -> dict:
        with patch.object(runtime, "get_indexer_service", return_value=service):
            return await asyncio.to_thread(resources.search, title, sites=["aipan"], **kwargs)

    async def test_episode_aliases_keep_primary_directory_title(self):
        detail = "https://www.aipan.me/api/movies/1/magnet-links"

        def directory(url, kwargs):
            movies = [{"id": 1, "title": "三体"}] if kwargs["params"]["q"] == "三体" else []
            return response(url, json.dumps({"movies": movies}))

        http = FakeHttp({
            AIPAN_SEARCH: directory,
            detail: response(detail, json.dumps({"items": [
                {"name": "三体 S01E02 1080p", "url": f"magnet:?xt=urn:btih:{HASH_ONE}"},
            ]})),
        })
        result = await self.search(self.service(http), original_title="三體", english_title="Three Body",
                                   media_type="tv", season=1, episode=2)
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("S01E02", result["items"][0]["title"])
        self.assertEqual(http.calls[0][1]["params"]["q"], "三体")

    async def test_alias_coverage_does_not_report_last_directory_as_total(self):
        def directory(url, kwargs):
            ids = range(1, 10) if kwargs["params"]["q"] == "三体" else range(20, 24)
            return response(url, json.dumps({"movies": [{"id": n, "title": "三体"} for n in ids]}))

        http = FakeHttp({AIPAN_SEARCH: directory})
        for index in (1, 2, 3, 20, 21, 22):
            url = f"https://www.aipan.me/api/movies/{index}/magnet-links"
            http.routes[url] = response(url, '{"items":[]}')
        result = await self.search(self.service(http), english_title="Three Body")
        status, = result["site_statuses"]
        self.assertEqual((status["status"], status["attempts"]), ("partial", 2))
        self.assertEqual(len(http.calls), 8)
        self.assertNotIn("3/4", status["message"])
        self.assertNotIn("3/4", result["errors"][0]["message"])

    async def test_sdk_distinguishes_limited_coverage_from_confirmed_empty(self):
        for count, total, found, expected_status in (
            (9, 9, True, "partial"),  # 实测形状，详情请求只取前三个。
            (4, None, False, "partial"),
            (2, 7, False, "partial"),  # 搜索响应只包含部分目录。
            (0, 7, False, "partial"),
            (3, 3, False, "empty"),
            (0, 0, False, "empty"),
        ):
            with self.subTest(count=count, total=total, found=found):
                movies = [{"id": index, "title": "三体"} for index in range(1, count + 1)]
                if found:
                    movies[1:1] = [{"id": "1", "title": "同一作品"}, {"id": "bad/id", "title": "不可用"}]
                routes = {AIPAN_SEARCH: response(AIPAN_SEARCH, json.dumps({"movies": movies, "total": total}))}
                for index in range(1, min(count, 3) + 1):
                    url = f"https://www.aipan.me/api/movies/{index}/magnet-links"
                    items = [{"name": f"三体 1080p {index}", "url": f"magnet:?xt=urn:btih:{index:040x}"}] if found else []
                    routes[url] = response(url, json.dumps({"items": items}))
                http = FakeHttp(routes)
                service = self.service(http)

                result = await self.search(service)
                status, = result["site_statuses"]
                limited = expected_status == "partial"
                expected_count = min(count, 3) if found else 0
                self.assertEqual((status["status"], status["count"]), (expected_status, expected_count))
                self.assertEqual(len(result["items"]), expected_count)
                self.assertEqual(result["sites_succeeded"], ["aipan"])
                self.assertEqual(result["partial"], limited)
                self.assertTrue(result["complete"])  # SDK 已结束本轮，覆盖范围另外报告。
                self.assertFalse(status["pagination_supported"])
                self.assertFalse(status["has_more"])
                self.assertIsNone(status["next_page"])
                self.assertEqual([error["code"] for error in result["errors"]], ["coverage_limited"] if limited else [])
                self.assertEqual([url for url, _ in http.calls], list(routes))

                repeated = await self.search(service)
                cached = found or not limited
                self.assertEqual(repeated["cached"], cached)
                self.assertEqual(repeated["partial"], limited)
                self.assertEqual(len(repeated["items"]), expected_count)
                self.assertEqual([url for url, _ in http.calls], list(routes) * (1 if cached else 2))

                if found:
                    self.assertIn("3/9", status["message"])
                    self.assertIn("3/9", result["errors"][0]["message"])
                if limited:
                    aggregate = await service.search_media(IndexerMediaSearchRequest.create(title="三体"), scope="agent")
                    coverage, = aggregate.errors
                    expected_total = None if total is not None and total > count else count
                    self.assertEqual((coverage.checked_candidates, coverage.total_candidates), (min(count, 3), expected_total))

    async def test_sdk_distinguishes_challenges_from_rate_limit_and_plain_http_failure(self):
        for status_code, body, headers, code, retryable in (
            (403, "<html>private marker</html>", {"cf-mitigated": "challenge"}, "challenge_required", False),
            (200, "<html>Just a moment</html>", {}, "challenge_required", False),
            (429, "<html>Too many requests</html>", {}, "rate_limited", True),
            (403, "<html>Forbidden</html>", {}, "unavailable", True),
        ):
            with self.subTest(status_code=status_code, code=code):
                http = FakeHttp({AIPAN_SEARCH: response(
                    AIPAN_SEARCH, body, status=status_code, content_type="text/html", headers=headers,
                )})
                service = self.service(http)

                result = await self.search(service, aliases=["另一个片名"])
                status, = result["site_statuses"]
                self.assertEqual((status["status"], status["code"], status["retryable"]), ("error", code, retryable))
                self.assertEqual(result["items"], [])
                self.assertEqual([error["code"] for error in result["errors"]], [code])
                self.assertNotIn(body, json.dumps(result))
                self.assertEqual([url for url, _ in http.calls], [AIPAN_SEARCH])

                if code == "challenge_required":
                    second = await self.search(service, "另一部电影")
                    cooldown, = second["site_statuses"]
                    self.assertEqual((cooldown["code"], cooldown["attempts"]), (code, 0))
                    self.assertEqual(len(http.calls), 1)

    async def test_sdk_detail_challenge_is_visible_with_or_without_successful_siblings(self):
        for found in (True, False):
            with self.subTest(found=found):
                first, challenged, failed = [f"https://www.aipan.me/api/movies/{index}/magnet-links" for index in (1, 2, 3)]
                movies = [{"id": index, "title": "别的片"} for index in range(1, 5)]
                detail = response(first, json.dumps({"items": [{"url": f"magnet:?xt=urn:btih:{HASH_ONE}"}]}))
                http = FakeHttp({
                    AIPAN_SEARCH: response(AIPAN_SEARCH, json.dumps({"movies": movies})),
                    first: detail if found else OSError("connection failed"),
                    challenged: response(challenged, "<html>Verify you are human</html>", status=403, content_type="text/html"),
                    failed: OSError("connection failed"),
                })
                service = self.service(http)

                result = await self.search(service, aliases=["另一个片名"])
                status, = result["site_statuses"]
                self.assertEqual(status["status"], "partial" if found else "error")
                self.assertEqual((status["code"], status["retryable"], status["attempts"]), ("challenge_required", False, 1))
                self.assertEqual([item["source_url"] for item in result["items"]], ["https://www.aipan.me/movie/1"] if found else [])
                expected_codes = {"challenge_required", "unavailable", "coverage_limited"} if found else {"challenge_required"}
                self.assertEqual({error["code"] for error in result["errors"]}, expected_codes)
                if found:
                    self.assertIn("3/4", status["message"])

                second = await self.search(service, "另一部电影")
                cooldown, = second["site_statuses"]
                self.assertEqual((cooldown["code"], cooldown["attempts"]), ("challenge_required", 0))
                self.assertEqual([url for url, _ in http.calls], [AIPAN_SEARCH, first, challenged, failed])
