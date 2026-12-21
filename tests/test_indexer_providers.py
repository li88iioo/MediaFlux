from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch

import httpx

from app.clients.http import (
    BrowserImpersonatingHttpClient,
    FixedHostHttpClient,
    HttpInvalidResponse,
    HttpResponse,
    HttpSecurityError,
)
from app.indexers.errors import IndexerResultExpired, IndexerUnavailable
from app.indexers.models import IndexerItem, IndexerMediaSearchRequest, IndexerSearchRequest
from app.indexers.providers.base import IndexerAdapter
from app.indexers.providers.btbtla import BTBtlaAdapter
from app.indexers.providers.mikan import MikanAdapter
from app.indexers.providers.nyaa import NyaaAdapter
from app.indexers.providers.piratebay import PirateBayAdapter
from app.indexers.registry import IndexerRegistry, build_default_registry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService, search_site_statuses

_INDEXER_FIXTURES = Path(__file__).with_name("fixtures") / "indexers"
NYAA_HTML = (_INDEXER_FIXTURES / "nyaa-search.html").read_bytes()

MIKAN_HTML = b"""
<table><tbody>
<tr class="js-search-results-row">
  <td><input class="js-episode-select" data-magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef" /></td>
  <td><a href="/Home/Episode/abc">[LoliHouse] Frieren 01 [1080p]</a></td>
</tr>
</tbody></table>
"""

BTBTLA_SEARCH_HTML = (_INDEXER_FIXTURES / "btbtla-search.html").read_bytes()

BTBTLA_DETAIL_HTML = (_INDEXER_FIXTURES / "btbtla-detail.html").read_bytes()
BTBTLA_DOWNLOAD_HTML = (_INDEXER_FIXTURES / "btbtla-download.html").read_bytes()

TPB_JSON = (_INDEXER_FIXTURES / "tpb-search.json").read_bytes()


class FakeHttpClient:
    def __init__(
        self,
        body: bytes,
        content_type: str = "text/html; charset=utf-8",
        status_code: int = 200,
    ):
        self.body = body
        self.content_type = content_type
        self.status_code = status_code
        self.responses = []
        self.status_codes = []
        self.content_types = []
        self.calls = []

    async def get(self, url: str, *, params=None, headers=None, max_redirects=3):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        body = self.responses.pop(0) if self.responses else self.body
        status_code = self.status_codes.pop(0) if self.status_codes else self.status_code
        content_type = self.content_types.pop(0) if self.content_types else self.content_type
        return HttpResponse(
            url=url,
            status_code=status_code,
            headers={"content-type": content_type},
            body=body,
        )


class ClosableHttpClient(FakeHttpClient):
    def __init__(self, body: bytes, content_type: str = "text/html; charset=utf-8"):
        super().__init__(body, content_type=content_type)
        self.close_calls = 0

    async def aclose(self):
        self.close_calls += 1


async def _record_sleep(calls: list[float], delay: float) -> None:
    calls.append(delay)


class IndexerProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_nyaa_native_pages_remain_complete_through_aggregation(self):
        template = NYAA_HTML[NYAA_HTML.index(b"<tr>"):NYAA_HTML.index(b"</tr>") + len(b"</tr>")]

        def page_body(numbers, *, has_more=False):
            rows = [template.replace(b"/123", f"/{number}".encode())
                    .replace(b"0123456789ABCDEF0123456789ABCDEF01234567", f"{number:040x}".encode())
                    .replace(b"Frieren 01", f"Demo S01E01 release{number}".encode()) for number in numbers]
            body = b'<table class="torrent-list"><tbody>' + b"".join(rows) + b"</tbody></table>"
            return body + (b'<ul class="pagination"><li><a href="/?p=2">Next</a></li></ul>' if has_more else b"")

        for has_more in (False, True):
            with self.subTest(has_more=has_more):
                first_body = page_body(range(1, 61), has_more=has_more)
                http = FakeHttpClient(first_body)
                http.responses = [first_body, first_body, page_body(range(61, 64))]
                adapter = NyaaAdapter(site_id="nyaa", site_name="Nyaa", base_url="https://nyaa.si/", http=http, default_enabled=True)
                service = IndexerService(registry=IndexerRegistry({"nyaa": adapter}), result_store=IndexerResultStore(), max_results_per_site=40)
                try:
                    with patch("socket.socket.connect", side_effect=AssertionError("network forbidden")):
                        native = await adapter.search(IndexerSearchRequest.create("Demo"))
                        first = await service.search_media(IndexerMediaSearchRequest.create(title="Demo", season=1, episode=1))
                        cached = await service.search_media(IndexerMediaSearchRequest.create(title="Demo", season=1, episode=1))
                        self.assertEqual(len(native.items), 60)
                        self.assertEqual({row.title for row in first.items}, {row.title for row in native.items})
                        self.assertEqual(len(cached.items), 60)
                        self.assertTrue(cached.cached)
                        self.assertEqual(first.site_truncated_counts, {"nyaa": 0})
                        self.assertEqual(first.has_more, has_more)
                        self.assertEqual(first.site_page_states["nyaa"].next_page, 2 if has_more else None)
                        self.assertFalse(first.partial)
                        self.assertTrue(first.complete)
                        if has_more:
                            second = await service.search_media(IndexerMediaSearchRequest.create(title="Demo", season=1, episode=1, page=2))
                            self.assertEqual(len(second.items), 3)
                            self.assertEqual(len({row.title for row in first.items + second.items}), 63)
                            self.assertFalse(second.has_more)
                            self.assertEqual(second.site_truncated_counts, {"nyaa": 0})
                        self.assertEqual(len(http.calls), 3 if has_more else 2)
                finally:
                    await service.aclose()

    async def test_tpb_builds_magnet_and_filters_unrelated_hot_results(self):
        adapter = PirateBayAdapter(
            http=FakeHttpClient(TPB_JSON, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual([item.title for item in page.items], ["Frieren S01 1080p"])
        item = page.items[0]
        self.assertEqual(item.category, "Video")
        self.assertEqual(item.size_bytes, 2147483648)
        self.assertEqual(item.seeders, 50)
        self.assertEqual(item.leechers, 3)
        assert item.magnet is not None
        self.assertIn("urn:btih:0123456789abcdef0123456789abcdef01234567", item.magnet)
        self.assertIn("dn=Frieren%20S01%201080p", item.magnet)
        self.assertIn("tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce", item.magnet)
        self.assertIn("tr=udp%3A%2F%2Fopen.stealth.si%3A80%2Fannounce", item.magnet)
        self.assertIn("tr=udp%3A%2F%2Fopen.demonii.com%3A1337%2Fannounce", item.magnet)

    async def test_tpb_normalizes_query_punctuation_before_local_filtering(self):
        payload = b'''[{"id":"1","name":"Dune Part Two 2024 2160p",\n          "info_hash":"0123456789ABCDEF0123456789ABCDEF01234567",\n          "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"}]'''
        adapter = PirateBayAdapter(
            http=FakeHttpClient(payload, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Dune: Part Two"))

        self.assertEqual([item.title for item in page.items], ["Dune Part Two 2024 2160p"])

    async def test_tpb_filters_non_video_categories_for_media_searches(self):
        payload = b'''[
          {"id":"1","name":"Demo Movie Video","info_hash":"0123456789ABCDEF0123456789ABCDEF01234567",
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"2","name":"Demo Movie Game","info_hash":"89ABCDEF0123456789ABCDEF0123456789ABCDEF",
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"401"}
        ]'''
        adapter = PirateBayAdapter(
            http=FakeHttpClient(payload, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Demo Movie", media_type="movie"))

        self.assertEqual([item.title for item in page.items], ["Demo Movie Video"])

    async def test_tpb_treats_api_no_result_sentinel_as_empty_page(self):
        http = FakeHttpClient(b'[{"id":"0"}]', content_type="application/json")

        page = await PirateBayAdapter(http=http).search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(page.items, [])
        self.assertFalse(page.has_more)
        self.assertFalse(page.pagination_supported)

    async def test_tpb_tracker_policy_deduplicates_and_rejects_invalid_urls(self):
        adapter = PirateBayAdapter(
            http=FakeHttpClient(TPB_JSON, content_type="application/json"),
            trackers=(
                "udp://tracker.example:6969/announce",
                "udp://tracker.example:6969/announce",
                "javascript:alert(1)",
                "https://user:secret@tracker.example/announce",
            ),
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))
        magnet = page.items[0].magnet or ""

        self.assertEqual(magnet.count("tracker.example"), 1)
        self.assertNotIn("javascript", magnet)
        self.assertNotIn("secret", magnet)

    async def test_tpb_rejects_malformed_json(self):
        adapter = PirateBayAdapter(
            http=FakeHttpClient(b"{", content_type="application/json"),
        )

        with self.assertRaises(HttpInvalidResponse):
            await adapter.search(IndexerSearchRequest.create("Frieren"))

    async def test_tpb_skips_invalid_info_hash(self):
        payload = TPB_JSON.replace(
            b"0123456789ABCDEF0123456789ABCDEF01234567",
            b"not-a-valid-info-hash",
        )
        adapter = PirateBayAdapter(
            http=FakeHttpClient(payload, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(page.items, [])

    async def test_tpb_skips_non_string_titles_and_info_hashes(self):
        payload = b"""[
          {"id":"1","name":"Frieren Valid","info_hash":"0123456789ABCDEF0123456789ABCDEF01234567",
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"2","name":["Frieren"],"info_hash":"89ABCDEF0123456789ABCDEF0123456789ABCDEF",
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"3","name":"Frieren Numeric Hash","info_hash":1111111111111111111111111111111111111111,
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"}
        ]"""
        adapter = PirateBayAdapter(
            http=FakeHttpClient(payload, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual([item.title for item in page.items], ["Frieren Valid"])

    async def test_tpb_skips_negative_numeric_records_without_aborting_search(self):
        payload = b"""[
          {"id":"1","name":"Frieren Valid","info_hash":"0123456789ABCDEF0123456789ABCDEF01234567",
           "size":"100","seeders":"1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"2","name":"Frieren Negative Size","info_hash":"89ABCDEF0123456789ABCDEF0123456789ABCDEF",
           "size":"-1","seeders":"1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"3","name":"Frieren Negative Seeders","info_hash":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
           "size":"100","seeders":"-1","leechers":"0","added":"1720000000","category":"201"},
          {"id":"4","name":"Frieren Negative Leechers","info_hash":"BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
           "size":"100","seeders":"1","leechers":"-1","added":"1720000000","category":"201"},
          {"id":"5","name":"Frieren Negative Added","info_hash":"CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC",
           "size":"100","seeders":"1","leechers":"0","added":"-1","category":"201"}
        ]"""
        adapter = PirateBayAdapter(
            http=FakeHttpClient(payload, content_type="application/json"),
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual([item.title for item in page.items], ["Frieren Valid"])

    async def test_tpb_page_two_is_empty_without_upstream_request(self):
        http = FakeHttpClient(TPB_JSON, content_type="application/json")

        page = await PirateBayAdapter(http=http).search(IndexerSearchRequest.create("Frieren", page=2))

        self.assertEqual(page.items, [])
        self.assertFalse(page.has_more)
        self.assertFalse(page.pagination_supported)
        self.assertEqual(http.calls, [])

    async def test_tpb_pacer_delays_repeated_search_slots(self):
        sleeps: list[float] = []
        times = iter([20.0, 20.0, 20.5, 21.0])
        monotonic = lambda: next(times)
        sleeper = lambda delay: _record_sleep(sleeps, delay)
        tpb = PirateBayAdapter(
            http=FakeHttpClient(TPB_JSON, content_type="application/json"),
            min_interval_seconds=1,
            monotonic=monotonic,
            sleeper=sleeper,
        )
        request = IndexerSearchRequest.create("Frieren")

        await tpb.wait_for_search_slot(request)
        await tpb.wait_for_search_slot(request)

        self.assertEqual(sleeps, [0.5])

    async def test_search_pacer_handles_zero_monotonic_origin(self):
        sleeps: list[float] = []
        times = iter([0.0, 0.0, 0.25, 1.0])
        adapter = PirateBayAdapter(
            http=FakeHttpClient(TPB_JSON, content_type="application/json"),
            min_interval_seconds=1,
            monotonic=lambda: next(times),
            sleeper=lambda delay: _record_sleep(sleeps, delay),
        )
        request = IndexerSearchRequest.create("Frieren")

        await adapter.wait_for_search_slot(request)
        await adapter.wait_for_search_slot(request)

        self.assertEqual(sleeps, [0.75])
    async def test_nyaa_parses_direct_downloads_counts_and_native_pagination(self):
        http = FakeHttpClient(NYAA_HTML)
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=http,
            default_enabled=True,
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))

        self.assertTrue(adapter.capabilities.pagination_supported)
        self.assertTrue(page.pagination_supported)
        self.assertTrue(page.has_more)
        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertEqual(item.site_id, "nyaa")
        self.assertEqual(item.title, "[Group] Frieren 01")
        self.assertEqual(item.seeders, 88)
        self.assertEqual(item.leechers, 4)
        self.assertEqual(item.downloads, 500)
        self.assertEqual(item.size_bytes, 1288490188)
        self.assertEqual(item.download_state, "ready")
        self.assertEqual(item.download_kinds, ("magnet", "torrent"))
        assert item.detail_url is not None
        self.assertTrue(item.detail_url.endswith("/view/123"))
        assert item.torrent_url is not None
        self.assertTrue(item.torrent_url.endswith("/download/123.torrent"))
        self.assertEqual(http.calls[0]["params"]["p"], "1")
        self.assertEqual(http.calls[0]["params"]["q"], "Frieren")

    async def test_nyaa_detects_mirror_div_pagination(self):
        mirror_html = NYAA_HTML.replace(
            b'<ul class="pagination">',
            b'<div class="pagination">',
        ).replace(b"</ul>", b"</div>")
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.net/",
            http=FakeHttpClient(mirror_html),
            default_enabled=True,
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))

        self.assertTrue(page.has_more)
        self.assertTrue(page.pagination_supported)

    async def test_nyaa_ignores_unrelated_pagination_component(self):
        unrelated_pagination = NYAA_HTML.replace(
            b'<ul class="pagination"><li><a href="/?p=2">Next</a></li></ul>',
            b'<footer><div class="pagination"><a href="/help?p=2">Next</a></div></footer>',
        )
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.net/",
            http=FakeHttpClient(unrelated_pagination),
            default_enabled=True,
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))

        self.assertFalse(page.has_more)

    async def test_nyaa_maps_requested_sort_to_upstream_subset(self):
        http = FakeHttpClient(NYAA_HTML)
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=http,
            default_enabled=True,
        )

        await adapter.search(IndexerSearchRequest.create("Frieren", sort_mode="published_desc"))
        await adapter.search(IndexerSearchRequest.create("Frieren", sort_mode="size_asc"))

        self.assertEqual((http.calls[0]["params"]["s"], http.calls[0]["params"]["o"]), ("id", "desc"))
        self.assertEqual((http.calls[1]["params"]["s"], http.calls[1]["params"]["o"]), ("size", "asc"))

    async def test_nyaa_ignores_comment_links_and_bad_rows(self):
        body = b"""
        <table class="torrent-list"><tbody>
        <tr>
          <td><a title="Anime">Anime</a></td>
          <td>
            <a href="/view/123#comments" title="Comments">2</a>
            <a href="/view/123" title="Tefuda ga Oome no Victoria 04">Real title</a>
          </td>
          <td><a href="/download/123.torrent">torrent</a><a href="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567">magnet</a></td>
          <td>1 GiB</td><td data-timestamp="1720000000">date</td><td>10</td><td>2</td><td>30</td>
        </tr>
        <tr>
          <td><a title="Anime">Anime</a></td>
          <td><a href="/view/999#comments" title="Comments">1</a></td>
          <td><a href="https://evil.example/file.torrent">torrent</a></td>
          <td>1 GiB</td><td>date</td><td>1</td><td>0</td><td>1</td>
        </tr>
        </tbody></table>
        """
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=FakeHttpClient(body),
            default_enabled=True,
        )

        page = await adapter.search(IndexerSearchRequest.create("Tefuda"))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0].title, "Tefuda ga Oome no Victoria 04")
        self.assertEqual(page.items[0].detail_url, "https://nyaa.si/view/123")
        self.assertFalse(page.complete)
        self.assertEqual([error.code for error in page.errors], ["invalid_response"])

    async def test_nyaa_falls_back_to_mirror_when_primary_is_unavailable(self):
        class ScriptedHttpClient:
            def __init__(self, outcomes):
                self.outcomes = list(outcomes)
                self.calls = []

            async def get(self, url, *, params=None, headers=None, max_redirects=3):
                self.calls.append({"url": url, "params": dict(params or {})})
                outcome = self.outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                status_code, body = outcome
                return HttpResponse(
                    url=url,
                    status_code=status_code,
                    headers={"content-type": "text/html; charset=utf-8"},
                    body=body,
                )

        broken_last_page = NYAA_HTML.split(b'<ul class="pagination">')[0].replace(b"/view/123", b"/unrecognized/123")
        for name, failure in (
            ("rate_limited", (429, b"")),
            ("connection_refused", httpx.ConnectError("connection refused")),
            ("disconnected", httpx.RemoteProtocolError("disconnected")),
            ("unreadable_last_page", (200, broken_last_page)),
        ):
            with self.subTest(failure=name):
                http = ScriptedHttpClient([failure, (200, NYAA_HTML), (200, NYAA_HTML)])
                adapter = NyaaAdapter(
                    site_id="nyaa",
                    site_name="Nyaa",
                    base_url="https://nyaa.si/",
                    http=http,
                    default_enabled=True,
                    mirror_base_urls=("https://nyaa.net/",),
                )

                page = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))

                self.assertEqual(len(http.calls), 2)
                self.assertTrue(http.calls[0]["url"].startswith("https://nyaa.si/"))
                self.assertTrue(http.calls[1]["url"].startswith("https://nyaa.net/"))
                self.assertEqual(len(page.items), 1)
                # 镜像返回的相对链接必须落在镜像域名上。
                self.assertEqual(page.items[0].detail_url, "https://nyaa.net/view/123")

                await adapter.search(IndexerSearchRequest.create("Frieren 2", page=1))
                self.assertEqual(len(http.calls), 3)
                self.assertTrue(
                    http.calls[2]["url"].startswith("https://nyaa.net/"),
                    "最近成功的镜像应成为下一次搜索首选，避免重复请求已限流主站",
                )

                resolved = await adapter.resolve(page.items[0])
                self.assertEqual(resolved.kind, "magnet")

    async def test_nyaa_endpoint_timeout_still_leaves_budget_for_mirror(self):
        class SlowPrimaryHttpClient:
            def __init__(self):
                self.calls = []

            async def get(self, url, *, params=None, headers=None, max_redirects=3):
                self.calls.append({"url": url, "params": dict(params or {})})
                if url.startswith("https://nyaa.si/"):
                    await asyncio.sleep(0.2)
                return HttpResponse(
                    url=url,
                    status_code=200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    body=NYAA_HTML,
                )

        http = SlowPrimaryHttpClient()
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=http,
            default_enabled=True,
            mirror_base_urls=("https://nyaa.net/",),
            endpoint_timeout_seconds=0.01,
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(len(http.calls), 2)
        self.assertTrue(http.calls[0]["url"].startswith("https://nyaa.si/"))
        self.assertTrue(http.calls[1]["url"].startswith("https://nyaa.net/"))

    async def test_nyaa_failed_endpoints_report_unavailable_but_cancellation_stops_immediately(self):
        for error, expected, calls in (
            (httpx.ConnectError("offline"), IndexerUnavailable, 2),
            (asyncio.CancelledError(), asyncio.CancelledError, 1),
        ):
            with self.subTest(error=type(error).__name__):
                http = FakeHttpClient(NYAA_HTML)
                adapter = NyaaAdapter(
                    site_id="nyaa", site_name="Nyaa", base_url="https://nyaa.si/", http=http,
                    default_enabled=True, mirror_base_urls=("https://nyaa.net/",),
                )
                with patch.object(http, "get", side_effect=error) as get:
                    with self.assertRaises(expected):
                        await adapter.search(IndexerSearchRequest.create("Frieren"))
                self.assertEqual(get.call_count, calls)

    async def test_nyaa_mirror_torrent_url_resolves_against_mirror_host(self):
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=FakeHttpClient(NYAA_HTML),
            default_enabled=True,
            mirror_base_urls=("https://nyaa.net/",),
        )
        stored = IndexerItem(
            site_id="nyaa",
            site_name="Nyaa",
            title="Frieren",
            detail_url="https://nyaa.net/view/123",
            torrent_url="https://nyaa.net/download/123.torrent",
            download_state="ready",
            download_kinds=("torrent",),
        )

        resolved = await adapter.resolve(stored)

        self.assertEqual(resolved.kind, "torrent")
        self.assertEqual(resolved.value, "https://nyaa.net/download/123.torrent")
        with self.assertRaises(HttpSecurityError):
            await adapter.resolve(IndexerItem(
                site_id="nyaa",
                site_name="Nyaa",
                title="Frieren",
                detail_url="https://evil.example/view/1",
                torrent_url="https://evil.example/download/1.torrent",
                download_state="ready",
                download_kinds=("torrent",),
            ))

    async def test_nyaa_parses_mirror_layout_with_class_based_counters(self):
        body = b"""
        <table class="table"><tbody>
        <tr class="torrent-info">
          <td><a class="cat-icon" title="Anime">Anime</a></td>
          <td><a href="/view/456" title="[Mirror] Frieren 02">[Mirror] Frieren 02</a></td>
          <td><a href="/download/456.torrent">torrent</a></td>
          <td class="col-size">700 MiB</td>
          <td class="col-date" title="2026-07-26T00:00:00Z">2026-07-26</td>
          <td class="num-s">42</td><td class="num-l">3</td><td class="num-c">120</td>
        </tr>
        </tbody></table>
        """
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.net/",
            http=FakeHttpClient(body),
            default_enabled=True,
        )

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertEqual(item.title, "[Mirror] Frieren 02")
        self.assertEqual(item.seeders, 42)
        self.assertEqual(item.leechers, 3)
        self.assertEqual(item.downloads, 120)
        self.assertEqual(item.size_text, "700 MiB")
        assert (item.published_at) is not None
        self.assertEqual(item.detail_url, "https://nyaa.net/view/456")

    async def test_nyaa_prefers_media_category_and_falls_back_to_all(self):
        empty_html = b'<table class="torrent-list"><tbody></tbody></table><p>No results found</p>'
        http = FakeHttpClient(NYAA_HTML)
        http.responses = [empty_html, NYAA_HTML]
        adapter = NyaaAdapter(
            site_id="nyaa",
            site_name="Nyaa",
            base_url="https://nyaa.si/",
            http=http,
            default_enabled=True,
        )

        page = await adapter.search(
            IndexerSearchRequest.create("Frieren", media_type="tv")
        )

        self.assertEqual(len(page.items), 1)
        self.assertEqual([call["params"]["c"] for call in http.calls], ["1_0", "0_0"])

    async def test_nyaa_keeps_native_continuation_when_current_category_rows_cannot_be_parsed(self):
        empty = b'<table class="torrent-list"><tbody></tbody></table><p>No results found</p>'
        broken_first_page = NYAA_HTML.replace(b"/view/123", b"/unrecognized/123")
        last_page = NYAA_HTML.split(b'<ul class="pagination">')[0]
        http = FakeHttpClient(last_page)
        http.responses = [broken_first_page, empty]
        adapter = NyaaAdapter(site_id="nyaa", site_name="Nyaa", base_url="https://nyaa.si/",
                              http=http, default_enabled=True)
        service = IndexerService(registry=IndexerRegistry({"nyaa": adapter}), result_store=IndexerResultStore())
        try:
            first = await service.search_media(IndexerMediaSearchRequest.create(title="Frieren", media_type="tv"))
            self.assertEqual(first.items, [])
            self.assertTrue(first.has_more)
            self.assertTrue(first.partial)
            self.assertEqual([error.code for error in first.errors], ["invalid_response"])
            self.assertEqual((first.site_page_states["nyaa"].next_page,
                              first.site_page_states["nyaa"].coverage_complete), (2, False))
            self.assertEqual(len(http.calls), 1)
            http.responses = []
            second = await service.search_media(IndexerMediaSearchRequest.create(title="Frieren", media_type="tv", page=2))
            self.assertEqual([item.title for item in second.items], ["[Group] Frieren 01"])
            self.assertFalse(second.has_more)
            self.assertEqual([(call["params"]["c"], call["params"]["p"]) for call in http.calls],
                             [("1_0", "1"), ("1_0", "2")])
        finally:
            await service.aclose()

    async def test_sukebei_prefers_adult_category_before_all(self):
        http = FakeHttpClient(NYAA_HTML)
        adapter = NyaaAdapter(
            site_id="sukebei",
            site_name="Sukebei",
            base_url="https://sukebei.nyaa.si/",
            http=http,
            default_enabled=False,
        )

        page = await adapter.search(IndexerSearchRequest.create("Example"))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(http.calls[0]["params"]["c"], "2_2")

    async def test_mikan_returns_page_one_without_inventing_pagination(self):
        http = FakeHttpClient(MIKAN_HTML)
        adapter = MikanAdapter(http=http)

        first = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))
        second = await adapter.search(IndexerSearchRequest.create("Frieren", page=2))

        self.assertFalse(adapter.capabilities.pagination_supported)
        self.assertFalse(first.pagination_supported)
        self.assertFalse(first.has_more)
        self.assertEqual(first.items[0].download_kinds, ("magnet",))
        self.assertEqual(first.items[0].detail_url, "https://mikanani.me/Home/Episode/abc")
        self.assertEqual(second.items, [])
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0]["params"], {"searchstr": "Frieren"})
        self.assertEqual(http.calls[0]["headers"]["Referer"], "https://mikanani.me/")

    async def test_mikan_malformed_rows_keep_verified_candidates_and_retry(self):
        broken_row = (b'<tr class="js-search-results-row"><td></td>'
                      b'<td><a href="/Home/Episode/broken">Frieren 02</a></td></tr>')
        for keep_valid in (False, True):
            with self.subTest(keep_valid=keep_valid):
                broken = (MIKAN_HTML.replace(b"</tbody>", broken_row + b"</tbody>") if keep_valid
                          else b"<table><tbody>" + broken_row + b"</tbody></table>")
                http = FakeHttpClient(MIKAN_HTML)
                http.responses = [broken] if keep_valid else [broken, broken]
                adapter = MikanAdapter(http=http)
                service = IndexerService(registry=IndexerRegistry({"mikan": adapter}), result_store=IndexerResultStore())
                try:
                    request = IndexerMediaSearchRequest.create(title="Frieren")
                    first = await service.search_media(request)
                    state, = search_site_statuses(service, first)
                    self.assertEqual((state["status"], state["code"]),
                                     ("partial" if keep_valid else "error", "invalid_response"))
                    self.assertFalse(first.site_page_states["mikan"].coverage_complete)
                    self.assertEqual(len(first.items), int(keep_valid))

                    # 全坏时普通重查也不能命中假的空缓存；有可用项时显式重试补全。
                    recovered = await service.search_media(request, retry=keep_valid)
                    self.assertFalse(recovered.cached)
                    self.assertFalse(recovered.partial)
                    self.assertEqual([item.title for item in recovered.items], ["[LoliHouse] Frieren 01 [1080p]"])
                    self.assertEqual([call["url"] for call in http.calls], [
                        "https://mikanani.me/Home/Search",
                        *([] if keep_valid else ["https://mikanime.tv/Home/Search"]),
                        "https://mikanani.me/Home/Search",
                    ])
                finally:
                    await service.aclose()

    async def test_mikan_fixture_extracts_torrent_size_and_published_time(self):
        fixture = (_INDEXER_FIXTURES / "mikan-search.html").read_bytes()
        adapter = MikanAdapter(http=FakeHttpClient(fixture))

        page = await adapter.search(IndexerSearchRequest.create("凡人修仙传"))

        self.assertEqual(len(page.items), 2)
        first = page.items[0]
        self.assertEqual(first.download_kinds, ("magnet", "torrent"))
        self.assertEqual(
            first.torrent_url,
            "https://mikanani.me/Download/20260822/"
            "a9091799ffb7c2cb0d3bfdc66697f1e308a9689e.torrent",
        )
        self.assertEqual(first.size_text, "1.15 GB")
        self.assertEqual(first.size_bytes, 1_150_000_000)
        assert (first.published_at) is not None
        self.assertEqual(page.items[1].size_bytes, 848_300_000)

    async def test_mikan_keeps_torrent_only_rows_downloadable(self):
        body = (
            b'<table><tr class="js-search-results-row"><td></td><td>'
            b'<a href="/Home/Episode/only">Torrent only</a></td><td>700 MiB</td>'
            b'<td><a href="/Download/only.torrent">DL</a></td></tr></table>'
        )
        adapter = MikanAdapter(http=FakeHttpClient(body))

        page = await adapter.search(IndexerSearchRequest.create("Torrent only"))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0].download_kinds, ("torrent",))
        resolved = await adapter.resolve(page.items[0])
        self.assertEqual(resolved.kind, "torrent")
        self.assertEqual(resolved.value, "https://mikanani.me/Download/only.torrent")

    async def test_mikan_falls_back_to_mirror_and_preserves_mirror_download_host(self):
        mirror_html = (
            b'<table><tr class="js-search-results-row"><td></td><td>'
            b'<a href="/Home/Episode/mirror">Mirror result</a></td><td>700 MiB</td>'
            b'<td><a href="/Download/mirror.torrent">DL</a></td></tr></table>'
        )
        http = FakeHttpClient(b"<html>domain parking</html>")
        http.responses = [b"<html>domain parking</html>", mirror_html]
        adapter = MikanAdapter(http=http)

        page = await adapter.search(IndexerSearchRequest.create("Mirror result"))

        self.assertEqual(len(http.calls), 2)
        self.assertEqual(http.calls[0]["url"], "https://mikanani.me/Home/Search")
        self.assertEqual(http.calls[1]["url"], "https://mikanime.tv/Home/Search")
        self.assertEqual(http.calls[1]["headers"]["Referer"], "https://mikanime.tv/")
        item = page.items[0]
        self.assertEqual(item.detail_url, "https://mikanime.tv/Home/Episode/mirror")
        self.assertEqual(item.torrent_url, "https://mikanime.tv/Download/mirror.torrent")
        resolved = await adapter.resolve(item)
        self.assertEqual(resolved.value, "https://mikanime.tv/Download/mirror.torrent")

    async def test_mikan_resolve_rejects_unregistered_mirror_host(self):
        stored = IndexerItem(
            site_id="mikan",
            site_name="Mikan",
            title="Unsafe",
            torrent_url="https://evil.example/file.torrent",
            download_state="ready",
            download_kinds=("torrent",),
        )

        with self.assertRaises(HttpSecurityError):
            await MikanAdapter(http=FakeHttpClient(MIKAN_HTML)).resolve(stored)

    async def test_btbtla_parses_redesigned_search_and_detail_layout(self):
        """改版布局：标题锚点换成 a.module-item-title，资源行只剩 module-row-info。"""
        search_html = """
        <div class="module-item">
          <a href="/detail/9001.html" class="module-item-title" title="Frieren Redesigned">Frieren Redesigned</a>
          <div class="module-item-caption"><span>2026</span><span>动漫</span><span>日本</span></div>
        </div>
        """.encode()
        detail_html = """
        <div class="module-list">
          <div class="module-row-info">
            <a class="module-row-text copy" href="/tdown/900101.html" title="Frieren.S02E01.torrent">
              <h4>Frieren S02E01 1080p [900MiB]</h4>
            </a>
          </div>
        </div>
        """.encode()
        http = FakeHttpClient(search_html)
        http.responses = [search_html, detail_html]
        adapter = BTBtlaAdapter(http=http)

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(len(page.items), 1)
        item = page.items[0]
        self.assertIn("Frieren S02E01", item.title)
        self.assertEqual(item.category, "动漫")
        assert item.detail_url is not None
        self.assertTrue(item.detail_url.endswith("/tdown/900101.html"))
        self.assertEqual(item.download_kinds, ("magnet", "torrent"))

    async def test_btbtla_search_expands_detail_into_concrete_torrent_resources(self):
        http = FakeHttpClient(BTBTLA_SEARCH_HTML)
        http.responses = [BTBTLA_SEARCH_HTML, BTBTLA_DETAIL_HTML]
        adapter = BTBtlaAdapter(http=http)

        page = await adapter.search(IndexerSearchRequest.create("Frieren", page=1))

        self.assertTrue(page.pagination_supported)
        self.assertFalse(page.has_more)
        self.assertEqual(len(http.calls), 2, "search should load only the best matching show detail")
        self.assertEqual(http.calls[1]["url"], "https://www.btbtlb.com/detail/frieren")
        self.assertEqual(len(page.items), 2, "cloud-drive /pdown entries must stay excluded")
        item = page.items[0]
        self.assertEqual(item.title, "Frieren S01E28 2160p")
        self.assertEqual(item.category, "Animation")
        self.assertEqual(item.size_text, "1.68GiB")
        self.assertEqual(item.size_bytes, int(1.68 * 1024**3))
        self.assertEqual(item.downloads, 5)
        self.assertEqual(item.download_state, "resolvable")
        self.assertEqual(item.download_kinds, ("magnet", "torrent"))
        self.assertEqual(item.detail_url, "https://www.btbtlb.com/tdown/848617892.html")

        http.responses = [BTBTLA_DOWNLOAD_HTML]
        resolved = await adapter.resolve(item)
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(http.calls[2]["url"], "https://www.btbtlb.com/tdown/848617892.html")
        self.assertEqual(resolved.kind, "magnet")
        self.assertIn("urn:btih:0123456789abcdef0123456789abcdef01234567", resolved.value)

    async def test_btbtla_prefers_complete_modern_resource_rows_when_layouts_coexist(self):
        search_html = b"""
        <div class="module-item">
          <a class="module-item-title" href="/detail/demo.html">Demo</a>
        </div>
        """
        detail_html = b"""
        <div id="download-list">
          <div class="module-row-one active">
            <div class="module-row-info">
              <a class="module-row-text" href="/tdown/1.html">Demo One [1GiB]</a>
            </div>
            <a class="btn-down" href="/tdown/1.html">11</a>
          </div>
          <div class="module-row-info">
            <a class="module-row-text" href="/tdown/2.html">Demo Two [2GiB]</a>
            <a class="btn-down" href="/tdown/2.html">22</a>
          </div>
          <div class="module-row-info">
            <a class="module-row-text" href="/tdown/3.html">Demo Three [3GiB]</a>
            <a class="btn-down" href="/tdown/3.html">33</a>
          </div>
          <div class="module-row-info">
            <a class="module-row-text" href="/tdown/2.html">Duplicate Two [2GiB]</a>
          </div>
          <div class="module-row-info">
            <a class="module-row-text" href="/pdown/cloud.html">Cloud Only [9GiB]</a>
          </div>
        </div>
        """
        http = FakeHttpClient(search_html)
        http.responses = [search_html, detail_html]

        page = await BTBtlaAdapter(http=http).search(IndexerSearchRequest.create("Demo"))

        self.assertEqual(
            [item.detail_url for item in page.items],
            [
                "https://www.btbtlb.com/tdown/1.html",
                "https://www.btbtlb.com/tdown/2.html",
                "https://www.btbtlb.com/tdown/3.html",
            ],
        )
        self.assertEqual([item.downloads for item in page.items], [11, 22, 33])

    async def test_btbtla_keeps_legacy_row_with_metadata_only_info_block(self):
        search_html = b"""
        <div class="module-item">
          <a class="module-item-title" href="/detail/legacy.html">Legacy</a>
        </div>
        """
        detail_html = b"""
        <div id="download-list">
          <div class="module-row-one active">
            <div class="module-row-info"><span>metadata only</span></div>
            <a class="module-row-text" href="/tdown/legacy.html">Legacy [1GiB]</a>
            <a class="btn-down" href="/tdown/legacy.html">8</a>
          </div>
        </div>
        """
        http = FakeHttpClient(search_html)
        http.responses = [search_html, detail_html]

        page = await BTBtlaAdapter(http=http).search(IndexerSearchRequest.create("Legacy"))

        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0].detail_url, "https://www.btbtlb.com/tdown/legacy.html")
        self.assertEqual(page.items[0].downloads, 8)

    async def test_btbtla_resolve_falls_back_to_trusted_torrent_url(self):
        download_html = b'<a href="/dlt/token-123">Torrent file</a>'
        adapter = BTBtlaAdapter(http=FakeHttpClient(download_html))
        stored = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="Frieren",
            detail_url="https://www.btbtlb.com/tdown/123.html",
            download_state="resolvable",
            download_kinds=("magnet", "torrent"),
        )

        resolved = await adapter.resolve(stored)

        self.assertEqual(resolved.kind, "torrent")
        self.assertEqual(resolved.value, "https://www.btbtlb.com/dlt/token-123")

    async def test_btbtla_uses_second_ranked_detail_when_first_has_no_resources(self):
        search_html = b"""
        <div class="module-item"><a class="module-item-title" href="/detail/first.html">Frieren</a></div>
        <div class="module-item"><a class="module-item-title" href="/detail/second.html">Frieren Season 2</a></div>
        """
        empty_detail = b'<div id="download-list"></div>'
        second_detail = b"""
        <div class="module-row-info">
          <a class="module-row-text" href="/tdown/second.html"><h4>Frieren S02E01 [900MiB]</h4></a>
        </div>
        """
        http = FakeHttpClient(search_html)
        http.responses = [search_html, empty_detail, second_detail]
        adapter = BTBtlaAdapter(http=http, max_detail_candidates=2)

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(len(http.calls), 3)
        self.assertEqual([item.title for item in page.items], ["Frieren S02E01"])

    async def test_btbtla_falls_back_from_www_to_apex_and_preserves_source_host(self):
        http = FakeHttpClient(b"<html>domain parking</html>")
        http.responses = [b"<html>domain parking</html>", BTBTLA_SEARCH_HTML, BTBTLA_DETAIL_HTML]
        adapter = BTBtlaAdapter(http=http)

        page = await adapter.search(IndexerSearchRequest.create("Frieren"))

        self.assertEqual(len(http.calls), 3)
        self.assertTrue(http.calls[0]["url"].startswith("https://www.btbtlb.com/search/"))
        self.assertTrue(http.calls[1]["url"].startswith("https://btbtlb.com/search/"))
        self.assertEqual(http.calls[2]["url"], "https://btbtlb.com/detail/frieren")
        self.assertEqual(page.items[0].detail_url, "https://btbtlb.com/tdown/848617892.html")

    async def test_btbtla_resolve_preserves_apex_torrent_host(self):
        stored = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="Demo",
            detail_url="https://btbtlb.com/tdown/123.html",
            download_state="resolvable",
            download_kinds=("magnet", "torrent"),
        )
        adapter = BTBtlaAdapter(
            http=FakeHttpClient(b'<a href="/dlt/token-123">seed</a>')
        )

        resolved = await adapter.resolve(stored)

        self.assertEqual(resolved.kind, "torrent")
        self.assertEqual(resolved.value, "https://btbtlb.com/dlt/token-123")

    async def test_btbtla_rejects_non_download_candidate_and_classifies_404(self):
        stored = IndexerItem(
            site_id="btbtla", site_name="BTBtla", title="Demo",
            detail_url="https://www.btbtlb.com/tdown/demo",
            download_state="resolvable", download_kinds=("magnet",),
        )
        http = FakeHttpClient('<a href="https://example.com/file">普通链接</a>'.encode())
        with self.assertRaises(HttpInvalidResponse):
            await BTBtlaAdapter(http=http).resolve(stored)

        with self.assertRaises(IndexerUnavailable):
            await BTBtlaAdapter(http=FakeHttpClient(b"not found", status_code=404)).search(
                IndexerSearchRequest.create("Demo")
            )
        expired_http = FakeHttpClient(b"not found", status_code=404)
        with self.assertRaises(IndexerResultExpired):
            await BTBtlaAdapter(http=expired_http).resolve(stored)

    async def test_btbtla_enforces_configured_minimum_interval(self):
        current = [100.0]
        sleeps = []

        async def sleeper(seconds):
            sleeps.append(seconds)
            current[0] += seconds

        adapter = BTBtlaAdapter(
            http=FakeHttpClient("<p>暂无</p>".encode()), min_interval_seconds=5,
            monotonic=lambda: current[0], sleeper=sleeper,
        )
        self.assertEqual(adapter.search_timeout_overhead_seconds(), 35.0)
        await adapter.search(IndexerSearchRequest.create("one"))
        await adapter.search(IndexerSearchRequest.create("two"))
        self.assertEqual(sleeps, [5.0])

    async def test_btbtla_detects_and_requests_native_search_pages(self):
        first_search = b"""
        <div class="module-item">
          <a class="module-item-title" href="/detail/first.html">Star Wars</a>
        </div>
        <a class="page-next" href="/search/Star%20Wars/2">Next</a>
        """
        second_search = b"""
        <div class="module-item">
          <a class="module-item-title" href="/detail/second.html">Star Wars</a>
        </div>
        <a class="page-number" href="/search/Star%20Wars/1">1</a>
        """
        first_detail = b"""
        <div id="download-list"><div class="module-row-info">
          <a class="module-row-text" href="/tdown/first.html">Star Wars First [1GiB]</a>
        </div></div>
        """
        second_detail = b"""
        <div id="download-list"><div class="module-row-info">
          <a class="module-row-text" href="/tdown/second.html">Star Wars Second [2GiB]</a>
        </div></div>
        """
        http = FakeHttpClient(first_search)
        http.responses = [first_search, first_detail, second_search, second_detail]
        adapter = BTBtlaAdapter(http=http)

        first = await adapter.search(IndexerSearchRequest.create("Star Wars", page=1))
        second = await adapter.search(IndexerSearchRequest.create("Star Wars", page=2))

        self.assertTrue(first.pagination_supported)
        self.assertTrue(first.has_more)
        self.assertEqual(first.page, 1)
        self.assertEqual([item.title for item in first.items], ["Star Wars First"])
        self.assertTrue(second.pagination_supported)
        self.assertFalse(second.has_more)
        self.assertEqual(second.page, 2)
        self.assertEqual([item.title for item in second.items], ["Star Wars Second"])
        self.assertEqual(
            [call["url"] for call in http.calls],
            [
                "https://www.btbtlb.com/search/Star%20Wars",
                "https://www.btbtlb.com/detail/first.html",
                "https://www.btbtlb.com/search/Star%20Wars/2",
                "https://www.btbtlb.com/detail/second.html",
            ],
        )

    async def test_btbtla_ignores_off_host_and_wrong_query_page_links(self):
        search_html = b"""
        <div class="module-item">
          <a class="module-item-title" href="/detail/demo.html">Demo</a>
        </div>
        <a class="page-next" href="https://evil.example/search/Demo/2">Unsafe</a>
        <a class="page-number" href="/search/Other/2">Other query</a>
        """
        detail_html = b"""
        <div id="download-list"><div class="module-row-info">
          <a class="module-row-text" href="/tdown/demo.html">Demo [1GiB]</a>
        </div></div>
        """
        http = FakeHttpClient(search_html)
        http.responses = [search_html, detail_html]

        page = await BTBtlaAdapter(http=http).search(IndexerSearchRequest.create("Demo"))

        self.assertFalse(page.has_more)

    async def test_btbtla_resolve_rejects_off_host_redirect_with_fake_transport(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={"Location": "https://evil.example/download"})

        client = FixedHostHttpClient(
            allowed_hosts={"www.btbtlb.com"},
            transport=httpx.MockTransport(handler),
            resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        self.addAsyncCleanup(client.aclose)
        adapter = BTBtlaAdapter(http=client)
        stored = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="Frieren",
            detail_url="https://www.btbtlb.com/detail/frieren",
            download_state="resolvable",
            download_kinds=("magnet",),
        )

        with self.assertRaises(HttpSecurityError):
            await adapter.resolve(stored)
        self.assertEqual(seen, ["https://www.btbtlb.com/detail/frieren"])

    async def test_registry_closes_all_clients_exposed_by_adapter(self):
        class FakeAdapter:
            site_id = "fake"

            def __init__(self, clients):
                self.clients = clients

            def iter_http_clients(self):
                return self.clients

        first_http = ClosableHttpClient(b"first")
        second_http = ClosableHttpClient(b"second")
        registry = IndexerRegistry(cast(dict[str, IndexerAdapter], {"fake": FakeAdapter((first_http, second_http))}))

        await registry.aclose()

        self.assertEqual(first_http.close_calls, 1)
        self.assertEqual(second_http.close_calls, 1)

    def test_default_registry_uses_browser_transport_for_challenged_sites(self):
        registry = build_default_registry()

        btbtla = registry.get("btbtla")
        assert isinstance(btbtla, BTBtlaAdapter)
        self.assertEqual(btbtla.site_name, "综合")
        for site in ("aipan", "dygang", "ys5266"):
            self.assertEqual(registry.get(site).site_id, site)
        assert isinstance(btbtla.http, BrowserImpersonatingHttpClient)
        self.assertEqual(btbtla.base_url, "https://www.btbtlb.com/")
        self.assertEqual(btbtla.mirror_base_urls, ("https://btbtlb.com/",))
        self.assertEqual(btbtla.http.sni_host, "btbtlb.com")
        self.assertIn("www.btbtlb.com", btbtla.http.allowed_hosts)
        self.assertIn("btbtlb.com", btbtla.http.allowed_hosts)
        mikan = registry.get("mikan")
        nyaa = registry.get("nyaa")
        piratebay = registry.get("tpb")
        assert isinstance(mikan, MikanAdapter)
        assert isinstance(nyaa, NyaaAdapter)
        assert isinstance(piratebay, PirateBayAdapter)
        self.assertEqual(mikan.mirror_base_urls, ("https://mikanime.tv/",))
        self.assertIn("mikanime.tv", mikan.http.allowed_hosts)
        self.assertTrue(nyaa.http.pin_resolved_address)
        self.assertTrue(mikan.http.pin_resolved_address)
        self.assertTrue(piratebay.http.pin_resolved_address)

    def test_default_registry_contains_supported_sites_and_disabled_sukebei(self):
        clients = {
            "nyaa": FakeHttpClient(NYAA_HTML),
            "sukebei": FakeHttpClient(NYAA_HTML),
            "mikan": FakeHttpClient(MIKAN_HTML),
            "btbtla": FakeHttpClient(BTBTLA_SEARCH_HTML),
            "tpb": FakeHttpClient(TPB_JSON, content_type="application/json"),
        }
        registry = build_default_registry(http_clients=clients)

        self.assertEqual(registry.ids(), ("nyaa", "sukebei", "mikan", "btbtla", "aipan", "dygang", "ys5266", "kpkuang", "tpb"))
        self.assertTrue(registry.get("nyaa").default_enabled)
        self.assertFalse(registry.get("sukebei").default_enabled)
        self.assertTrue(registry.get("sukebei").capabilities.pagination_supported)
        self.assertEqual(registry.get("sukebei").base_url, "https://sukebei.nyaa.si/")
        self.assertTrue(registry.get("mikan").default_enabled)
        self.assertTrue(registry.get("btbtla").default_enabled)
        self.assertTrue(registry.get("btbtla").capabilities.pagination_supported)
        self.assertTrue(registry.get("tpb").default_enabled)
        self.assertEqual(registry.get("tpb").capabilities.download_kinds, ("magnet",))


if __name__ == "__main__":
    unittest.main()
