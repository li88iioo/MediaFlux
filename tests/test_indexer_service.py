from __future__ import annotations

import asyncio
import os
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import cast
from unittest.mock import AsyncMock, patch

from app.clients.http import HttpSecurityError
from app.indexers.downloads import _resolve
from app.indexers.errors import (
    IndexerChallengeRequired,
    IndexerQueryRejected,
    IndexerRateLimited,
    IndexerUnavailable,
    IndexerValidationError,
)
from app.indexers.models import (
    IndexerItem,
    IndexerMediaSearchRequest,
    IndexerPage,
    IndexerProviderError,
    ResolvedDownload,
)
from app.indexers.providers.base import IndexerAdapter, report_page
from app.indexers.ranking import candidate_sort_key
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService, search_payload

HASH = "0123456789abcdef0123456789abcdef01234567"


class FakeAdapter(IndexerAdapter):
    def __init__(
        self,
        site_id,
        items=None,
        *,
        delay=0,
        error=None,
        resolve_error=None,
        default_enabled=True,
        tracker=None,
        has_more=False,
    ):
        self.site_id = site_id
        self.site_name = site_id.upper()
        self.default_enabled = default_enabled
        self.items = list(items or [])
        self.delay = delay
        self.error = error
        self.resolve_error = resolve_error
        self.calls = 0
        self.resolve_calls = []
        self.tracker = tracker
        self.has_more = has_more

    async def search(self, request):
        self.calls += 1
        if self.tracker is not None:
            self.tracker["active"] += 1
            self.tracker["maximum"] = max(
                self.tracker["maximum"], self.tracker["active"]
            )
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.error:
                raise self.error
            return IndexerPage(
                items=list(self.items),
                page=request.page,
                has_more=self.has_more,
                pagination_supported=True,
            )
        finally:
            if self.tracker is not None:
                self.tracker["active"] -= 1

    async def resolve(self, stored_result):
        self.resolve_calls.append(stored_result)
        if self.resolve_error:
            raise self.resolve_error
        return ResolvedDownload(kind="magnet", value=f"magnet:?xt=urn:btih:{HASH}")

    def http_client_for_result(self, stored_result):
        return None


class CrossLoopAdapter(FakeAdapter):
    def __init__(self, site_id, items, barrier):
        super().__init__(site_id, items)
        self.barrier = barrier
        self._calls_lock = threading.Lock()

    async def search(self, request):
        with self._calls_lock:
            self.calls += 1
        await asyncio.to_thread(self.barrier.wait)
        return IndexerPage(
            items=list(self.items),
            page=request.page,
            has_more=False,
            pagination_supported=True,
        )


class SlotDelayedAdapter(FakeAdapter):
    def __init__(self, site_id, items, *, slot_delay):
        super().__init__(site_id, items)
        self.slot_delay = slot_delay
        self.slot_calls = 0

    async def wait_for_search_slot(self, request):
        self.slot_calls += 1
        await asyncio.sleep(self.slot_delay)


class TimeoutOverheadAdapter(FakeAdapter):
    def __init__(self, site_id, items, *, delay, overhead_seconds):
        super().__init__(site_id, items, delay=delay)
        self.overhead_seconds = overhead_seconds

    def search_timeout_overhead_seconds(self):
        return self.overhead_seconds


class ShutdownAwareAdapter(FakeAdapter):
    def __init__(self, site_id, items):
        super().__init__(site_id, items)
        self.search_started = asyncio.Event()
        self.search_finished = asyncio.Event()
        self.resolve_started = asyncio.Event()
        self.resolve_finished = asyncio.Event()

    async def search(self, request):
        self.calls += 1
        self.search_started.set()
        try:
            return await asyncio.Future[IndexerPage]()
        finally:
            self.search_finished.set()

    async def resolve(self, stored_result):
        self.resolve_calls.append(stored_result)
        self.resolve_started.set()
        try:
            return await asyncio.Future[ResolvedDownload]()
        finally:
            self.resolve_finished.set()


class ShutdownAwareRegistry(IndexerRegistry):
    def __init__(self, adapter: ShutdownAwareAdapter, *, finished: asyncio.Event):
        super().__init__(cast(dict[str, IndexerAdapter], {adapter.site_id: adapter}))
        self.finished = finished
        self.closed = False
        self.closed_after_operation = False

    async def aclose(self):
        self.closed_after_operation = self.finished.is_set()
        self.closed = True


class QueryAwareAdapter(FakeAdapter):
    def __init__(self, site_id, items_by_query):
        super().__init__(site_id)
        self.items_by_query = {
            query: list(items) for query, items in items_by_query.items()
        }
        self.queries = []
        self.media_types = []
        self.sort_modes = []
        self.seasons = []
        self.episodes = []

    async def search(self, request):
        self.calls += 1
        self.queries.append(request.query)
        self.media_types.append(request.media_type)
        self.sort_modes.append(request.sort_mode)
        self.seasons.append(request.season)
        self.episodes.append(request.episode)
        return IndexerPage(
            items=list(self.items_by_query.get(request.query, [])),
            page=request.page,
            has_more=False,
            pagination_supported=True,
        )


class SlowQueryAwareAdapter(QueryAwareAdapter):
    def __init__(self, site_id, items_by_query, *, delay):
        super().__init__(site_id, items_by_query)
        self.delay = delay

    async def search(self, request):
        self.calls += 1
        self.queries.append(request.query)
        self.media_types.append(request.media_type)
        self.sort_modes.append(request.sort_mode)
        self.seasons.append(request.season)
        self.episodes.append(request.episode)
        await asyncio.sleep(self.delay)
        return IndexerPage(
            items=list(self.items_by_query.get(request.query, [])),
            page=request.page,
            has_more=False,
            pagination_supported=True,
        )


class PartiallyFailingQueryAdapter(QueryAwareAdapter):
    def __init__(self, site_id, items_by_query, *, failing_query, error):
        super().__init__(site_id, items_by_query)
        self.failing_query = failing_query
        self.query_error = error

    async def search(self, request):
        if request.query == self.failing_query:
            self.calls += 1
            self.queries.append(request.query)
            self.media_types.append(request.media_type)
            self.sort_modes.append(request.sort_mode)
            self.seasons.append(request.season)
            self.episodes.append(request.episode)
            raise self.query_error
        return await super().search(request)


def item(site_id, title, *, magnet=None, seeders=0, published_at=None, size_bytes=None):
    return IndexerItem(
        site_id=site_id,
        site_name=site_id.upper(),
        title=title,
        magnet=magnet,
        seeders=seeders,
        published_at=published_at,
        size_bytes=size_bytes,
        download_state="ready" if magnet else "unavailable",
        download_kinds=("magnet",) if magnet else (),
    )


class IndexerServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)
        self.store = IndexerResultStore(ttl_seconds=300, clock=lambda: self.now)

    def service(self, adapters, **kwargs):
        return IndexerService(
            registry=IndexerRegistry(
                {adapter.site_id: adapter for adapter in adapters}
            ),
            result_store=self.store,
            clock=lambda: self.now,
            cache_ttl_seconds=kwargs.pop("cache_ttl_seconds", 30),
            site_timeout_seconds=kwargs.pop("site_timeout_seconds", 0.2),
            total_timeout_seconds=kwargs.pop("total_timeout_seconds", 0.4),
            max_results_per_site=kwargs.pop("max_results_per_site", 2),
            max_concurrency=kwargs.pop("max_concurrency", 2),
            **kwargs,
        )

    async def test_query_rejection_tries_complete_alias_without_poisoning_site(self):
        for found in ([], [item("dygang", "Allowed", magnet=f"magnet:?xt=urn:btih:{HASH}")]):
            with self.subTest(has_results=bool(found)):
                adapter=PartiallyFailingQueryAdapter("dygang", {"Allowed":found}, failing_query="Forbidden", error=IndexerQueryRejected("private fixture detail"))
                service=self.service([adapter])
                result=await service.search_media(
                    IndexerMediaSearchRequest.create(title="Forbidden", aliases=["Allowed"]),
                    scope="agent",
                )
                self.assertEqual(adapter.queries,["Forbidden","Allowed"])
                self.assertEqual(len(result.items),len(found))
                self.assertFalse(result.errors)
                self.assertFalse(result.partial)
                self.assertEqual(result.sites_succeeded,("dygang",))
                self.assertNotIn("dygang",service._breaker_states)

    async def test_repeated_bad_queries_do_not_cool_down_a_healthy_site(self):
        adapter=FakeAdapter("dygang",error=IndexerQueryRejected("private rejected query"))
        service=self.service([adapter],breaker_failure_threshold=2)
        for query in ("bad-one","bad-two","bad-three"):
            result=await service.search(query, scope="agent")
            self.assertEqual(result.errors[0].code,"query_rejected")
            self.assertNotIn("private",result.errors[0].message)
        self.assertEqual(adapter.calls,3)
        self.assertNotIn("dygang",service._breaker_states)
        adapter.error=None
        healthy=await service.search("good", scope="agent")
        self.assertFalse(healthy.errors)
        self.assertEqual(adapter.calls,4)

    async def test_challenge_cools_only_affected_site_and_preserves_healthy_results(self):
        blocked=FakeAdapter("dygang",error=IndexerChallengeRequired("raw verification HTML"))
        healthy=FakeAdapter("nyaa",[item("nyaa","Good",magnet=f"magnet:?xt=urn:btih:{HASH}")])
        service=self.service([blocked,healthy])
        first=await service.search("first", scope="agent")
        second=await service.search("second", scope="agent")
        self.assertEqual(blocked.calls,1)
        self.assertEqual(healthy.calls,2)
        for result in (first,second):
            self.assertEqual(len(result.items),1)
            self.assertEqual(result.errors[0].site_id,"dygang")
            self.assertEqual(result.errors[0].code,"challenge_required")
            self.assertNotIn("raw verification",result.errors[0].message)

    async def test_partial_detail_rejection_preserves_items_and_stops_aliases(self):
        for code in ("rate_limited","challenge_required"):
            with self.subTest(code=code):
                class Partial(QueryAwareAdapter):
                    async def search(self, request):
                        result=await super().search(request)
                        result.errors=(IndexerProviderError("dygang",code,"safe reason"),)
                        return result
                adapter=Partial("dygang",{"First":[item("dygang","Unrelated upload",magnet=f"magnet:?xt=urn:btih:{HASH}")]})
                service=self.service([adapter])
                result=await service.search_media(
                    IndexerMediaSearchRequest.create(title="First", aliases=["Second"]),
                    scope="agent",
                )
                self.assertEqual(adapter.queries,["First"])
                self.assertEqual(len(result.items),1)
                self.assertTrue(result.partial)
                self.assertEqual(result.errors[0].site_id,"dygang")
                second=await service.search("new-query", scope="agent")
                self.assertEqual(second.errors[0].code,code)
                self.assertEqual(adapter.calls,1)

    async def test_nyaa_bilingual_search_merges_even_after_a_strong_first_hit(self):
        media = IndexerMediaSearchRequest.create(title="凡人修仙传", english_title="Fanren Xiu Xian Chuan", season=1, episode=192)
        shared = f"magnet:?xt=urn:btih:{HASH}"
        first = item("nyaa", "Fanren Xiu Xian Chuan S01E192 [4K]", magnet=shared)
        second = item("nyaa", "凡人修仙传 S01E192 [1080p]", magnet="magnet:?xt=urn:btih:" + "b" * 40)
        adapter = QueryAwareAdapter("nyaa", {"Fanren Xiu Xian Chuan S01E192": [first], "凡人修仙传": [first, second]})
        service = self.service([adapter])
        result = await service.search_media(media)
        self.assertEqual(adapter.queries, ["Fanren Xiu Xian Chuan S01E192", "凡人修仙传"])
        self.assertEqual({row.magnet for row in result.items}, {shared, second.magnet})
        self.assertFalse(result.partial)
        cached = await service.search_media(media)
        self.assertTrue(cached.cached)
        self.assertEqual(adapter.calls, 2)
        self.assertNotEqual([row.result_id for row in result.items], [row.result_id for row in cached.items])

    async def test_nyaa_empty_second_language_does_not_trigger_needless_third_query(self):
        media = IndexerMediaSearchRequest.create(title="凡人修仙传", english_title="Fanren Xiu Xian Chuan", season=1, episode=192)
        adapter = QueryAwareAdapter("nyaa", {"Fanren Xiu Xian Chuan S01E192": [
            item("nyaa", "Fanren Xiu Xian Chuan S01E192 [4K]", magnet=f"magnet:?xt=urn:btih:{HASH}"),
        ]})
        result = await self.service([adapter]).search_media(media)
        self.assertEqual(adapter.queries, ["Fanren Xiu Xian Chuan S01E192", "凡人修仙传"])
        self.assertEqual(len(result.items), 1)

    async def test_keyword_search_does_not_guess_aliases_or_reuse_media_alias_cache(self):
        primary = "Caller Supplied English Title"
        nyaa = QueryAwareAdapter("nyaa", {primary: [
            item("nyaa", primary + " S01E192 [4K]", magnet=f"magnet:?xt=urn:btih:{HASH}"),
        ]})
        mikan = QueryAwareAdapter("mikan", {})
        service = self.service([nyaa, mikan])
        result = await service.search("凡人修仙传")
        self.assertEqual(nyaa.queries, ["凡人修仙传"])
        self.assertEqual(mikan.queries, ["凡人修仙传"])
        self.assertEqual(result.items, [])
        media = IndexerMediaSearchRequest.create(title="凡人修仙传", english_title=primary)
        explicit = await service.search_media(media, ("nyaa",))
        self.assertEqual(nyaa.queries, ["凡人修仙传", primary, "凡人修仙传"])
        self.assertIn("title_contains", explicit.items[0].match_reasons)
        plain = await service.search_media(IndexerMediaSearchRequest.create(title="凡人修仙传"), ("nyaa",))
        self.assertEqual(plain.items, [])
        self.assertEqual(nyaa.queries[-1], "凡人修仙传")
        cached = await service.search("凡人修仙传")
        self.assertTrue(cached.cached)
        self.assertEqual(cached.items, [])
        self.assertEqual(nyaa.calls, 4)

    async def test_nyaa_bilingual_rate_limit_keeps_earlier_verified_candidates(self):
        media = IndexerMediaSearchRequest.create(title="凡人修仙传", english_title="Fanren Xiu Xian Chuan")
        adapter = PartiallyFailingQueryAdapter("nyaa", {"Fanren Xiu Xian Chuan": [
            item("nyaa", "Fanren Xiu Xian Chuan [4K]", magnet=f"magnet:?xt=urn:btih:{HASH}"),
        ]}, failing_query="凡人修仙传", error=IndexerRateLimited())
        result = await self.service([adapter]).search_media(media)
        self.assertEqual(adapter.queries, ["Fanren Xiu Xian Chuan", "凡人修仙传"])
        self.assertEqual(len(result.items), 1)
        self.assertTrue(result.partial)
        self.assertEqual(result.errors[0].code, "rate_limited")

    async def test_bilingual_first_results_arrive_before_slow_second_and_cancel_reaps_it(self):
        class DelayedChinese(QueryAwareAdapter):
            cancelled = False
            async def search(self, request):
                if request.query == "凡人修仙传":
                    try:
                        await asyncio.Event().wait()
                    finally:
                        self.cancelled = True
                return await super().search(request)
        primary = "Fanren Xiu Xian Chuan"
        adapter = DelayedChinese("nyaa", {primary: [item("nyaa", primary + " [4K]", magnet=f"magnet:?xt=urn:btih:{HASH}")]})
        service = self.service([adapter], site_timeout_seconds=2, total_timeout_seconds=3)
        arrived = asyncio.Event()
        frames = []
        def progress(result):
            if result.items:
                frames.append(result)
                arrived.set()
        task = asyncio.create_task(service.search_media(
            IndexerMediaSearchRequest.create(title="凡人修仙传", english_title=primary), on_progress=progress,
        ))
        try:
            await asyncio.wait_for(arrived.wait(), 1)
            self.assertFalse(task.done())
            self.assertFalse(frames[0].complete)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            task.cancel()
            await service.aclose()
        self.assertTrue(adapter.cancelled)

    async def test_empire_first_candidates_survive_slow_alias_total_timeout(self):
        class SlowAlias(QueryAwareAdapter):
            cancelled = False
            async def search(self, request):
                if request.query == "Alternate":
                    try:
                        await asyncio.Event().wait()
                    finally:
                        self.cancelled = True
                return await super().search(request)

        for site in ("dygang", "ys5266"):
            with self.subTest(site=site):
                adapter = SlowAlias(site, {"Primary": [item(site, "Other name", magnet=f"magnet:?xt=urn:btih:{HASH}")]})
                service = self.service([adapter], site_timeout_seconds=1, total_timeout_seconds=0.1)
                with patch.object(service, "_site_plan_quality_satisfied", return_value=False):
                    result = await service.search_media(
                        IndexerMediaSearchRequest.create(title="Primary", aliases=["Alternate"]),
                        scope="agent",
                    )
                self.assertEqual(len(result.items), 1)
                self.assertTrue(result.partial)
                self.assertEqual(result.errors[0].code, "timeout")
                self.assertTrue(adapter.cancelled)

    async def test_total_timeout_keeps_earlier_alias_pagination_and_candidates(self):
        first = item("btbtla", "Demo S01E01", magnet=f"magnet:?xt=urn:btih:{HASH}")
        second = item("btbtla", "Demo S01E03", magnet="magnet:?xt=urn:btih:" + "b" * 40)
        next_page = item("btbtla", "Demo S01E02", magnet="magnet:?xt=urn:btih:" + "c" * 40)
        prior_error = IndexerProviderError("btbtla", "coverage_limited", "partial catalog")
        adapter = FakeAdapter("btbtla")
        service = self.service([adapter], site_timeout_seconds=2, total_timeout_seconds=0.15)
        request = IndexerMediaSearchRequest.create(title="Demo", aliases=["演示"], season=1, episode=2)
        cancelled = asyncio.Event()

        async def search(request):
            if request.page == 2:
                return IndexerPage([next_page], 2, False, True)
            if request.query == "Demo":
                return IndexerPage([first], 1, True, True, errors=(prior_error,), total_items=3)
            report_page("btbtla", IndexerPage([second], 1, False, True, complete=False))
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch.object(adapter, "search", side_effect=search) as provider:
            result = await service.search_media(request)
            self.assertTrue(cancelled.is_set())
            self.assertEqual({entry.title for entry in result.items}, {first.title, second.title})
            self.assertEqual([error.code for error in result.errors], ["timeout", "coverage_limited"])
            self.assertEqual(result.site_collected_counts, {"btbtla": 4})
            self.assertEqual(result.site_truncated_counts, {"btbtla": 2})
            self.assertTrue(result.complete and result.partial)
            self.assertTrue(result.has_more)
            self.assertEqual(result.site_page_states["btbtla"].next_page, 2)
            self.assertFalse(result.site_page_states["btbtla"].coverage_complete)

            cached = await service.search_media(request)
            self.assertTrue(cached.cached and cached.has_more)
            following = await service.search_media(replace(request, page=2))
            self.assertEqual([entry.title for entry in following.items], [next_page.title])
            self.assertFalse(following.partial or following.has_more)
            self.assertEqual([(call.args[0].query, call.args[0].page) for call in provider.call_args_list],
                             [("Demo", 1), ("演示", 1), ("Demo", 2)])

    async def test_retired_site_in_old_request_never_executes_or_expands_scope(self):
        active = FakeAdapter("btbtla", [item("btbtla", "valid resource")])
        retired = FakeAdapter("1lou", error=AssertionError("retired adapter must never run"))
        service = self.service([active, retired])
        result = await service.search("Demo", site_ids=("1lou", "btbtla"))
        self.assertEqual(result.sites_attempted, ("btbtla",))
        self.assertEqual(active.calls, 1)
        self.assertEqual(retired.calls, 0)
        self.assertFalse(result.errors)
        with self.assertRaises(IndexerValidationError) as caught:
            await service.search("Demo", site_ids=("1lou",))
        self.assertIn("重新选择", caught.exception.public_message)
        self.assertEqual(active.calls, 1)
        self.assertEqual(retired.calls, 0)

    async def test_partial_success_preserves_good_site_page_and_returns_safe_error(self):
        good = FakeAdapter(
            "nyaa", [item("nyaa", "one"), item("nyaa", "two"), item("nyaa", "three")]
        )
        bad = FakeAdapter(
            "mikan", error=IndexerUnavailable("internal upstream detail must not leak")
        )
        service = self.service([good, bad])

        result = await service.search("Frieren", page=1, site_ids=("nyaa", "mikan"))

        self.assertTrue(result.partial)
        self.assertEqual(result.sites_attempted, ("nyaa", "mikan"))
        self.assertEqual(result.sites_succeeded, ("nyaa",))
        self.assertEqual([entry.site_id for entry in result.errors], ["mikan"])
        self.assertEqual(result.errors[0].code, "unavailable")
        self.assertNotIn("internal upstream", result.errors[0].message)
        self.assertEqual([entry.title for entry in result.items], ["one", "two", "three"])
        self.assertEqual(result.site_truncated_counts, {"nyaa": 0})
        self.assertTrue(all(entry.result_id for entry in result.items))
        assert result.items[0].result_id is not None
        self.assertEqual(self.store.get(result.items[0].result_id).title, "one")

    async def test_media_search_uses_site_queries_and_stops_after_quality_hit(self):
        media = IndexerMediaSearchRequest.create(
            title="奇招百出的维多利亚",
            original_title="手札が多めのビクトリア",
            english_title="Victoria of Many Faces",
            aliases=["Tefuda ga Oome no Victoria"],
            year=2026,
            media_type="tv",
        )
        nyaa = QueryAwareAdapter(
            "nyaa",
            {
                "手札が多めのビクトリア": [
                    item(
                        "nyaa",
                        "手札が多めのビクトリア 2026 1080p",
                        magnet=f"magnet:?xt=urn:btih:{HASH}",
                    )
                ]
            },
        )
        mikan = QueryAwareAdapter(
            "mikan",
            {
                "奇招百出的维多利亚": [
                    item(
                        "mikan",
                        "奇招百出的维多利亚 2026 1080p",
                        magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef",
                    )
                ]
            },
        )
        service = self.service([nyaa, mikan])

        result = await service.search_media(media, site_ids=("nyaa", "mikan"))

        self.assertEqual(
            nyaa.queries,
            ["Tefuda ga Oome no Victoria", "手札が多めのビクトリア"],
        )
        self.assertEqual(mikan.queries, ["奇招百出的维多利亚"])
        self.assertEqual(nyaa.media_types, ["tv", "tv"])
        self.assertEqual(mikan.media_types, ["tv"])
        self.assertEqual(
            [entry.title for entry in result.items],
            ["手札が多めのビクトリア 2026 1080p", "奇招百出的维多利亚 2026 1080p"],
        )
        self.assertEqual(
            result.site_queries,
            {"nyaa": "手札が多めのビクトリア", "mikan": "奇招百出的维多利亚"},
        )
        self.assertEqual(result.site_attempt_counts, {"nyaa": 2, "mikan": 1})
        self.assertEqual(result.query, "奇招百出的维多利亚")

    async def test_low_quality_nonempty_alias_does_not_suppress_better_later_alias(
        self,
    ):
        media = IndexerMediaSearchRequest.create(
            title="本地标题",
            original_title="原題",
            aliases=["Romanized Alias", "English Alias"],
            year=2026,
            media_type="tv",
        )
        adapter = QueryAwareAdapter(
            "nyaa",
            {
                "Romanized Alias": [item("nyaa", "Old unrelated upload")],
                "原題": [
                    item(
                        "nyaa",
                        "原題 2026 1080p",
                        magnet=f"magnet:?xt=urn:btih:{HASH}",
                    )
                ],
            },
        )
        service = self.service([adapter])

        result = await service.search_media(media, ("nyaa",))

        self.assertEqual(adapter.queries, ["Romanized Alias", "原題"])
        self.assertEqual(result.site_attempt_counts, {"nyaa": 2})
        self.assertEqual(result.items[0].title, "原題 2026 1080p")
        self.assertIn("Old unrelated upload", [entry.title for entry in result.items])

    async def test_later_alias_failure_preserves_earlier_items_and_marks_partial(self):
        media = IndexerMediaSearchRequest.create(
            title="本地标题",
            original_title="原題",
            aliases=["Romanized Alias"],
            year=2026,
            media_type="tv",
        )
        earlier = item(
            "nyaa",
            "Old unrelated upload",
            magnet=f"magnet:?xt=urn:btih:{HASH}",
        )
        adapter = PartiallyFailingQueryAdapter(
            "nyaa",
            {"Romanized Alias": [earlier]},
            failing_query="原題",
            error=IndexerUnavailable("alias failed"),
        )
        service = self.service([adapter])

        result = await service.search_media(media, ("nyaa",))

        self.assertEqual(adapter.queries, ["Romanized Alias", "原題"])
        self.assertEqual([entry.title for entry in result.items], [earlier.title])
        self.assertEqual(result.sites_succeeded, ("nyaa",))
        self.assertTrue(result.partial)
        self.assertEqual(result.errors[0].code, "unavailable")

    async def test_episode_intent_is_propagated_and_exact_result_stops_plan(self):
        media = IndexerMediaSearchRequest.create(
            title="九门",
            english_title="Mystic Nine",
            year=2026,
            media_type="tv",
            sort_mode="published_desc",
            season=2,
            episode=30,
        )
        adapter = QueryAwareAdapter(
            "btbtla",
            {
                "九门": [
                    item(
                        "btbtla",
                        "九门[第30集].Mystic.Nine.S02.2026.1080p",
                        magnet=f"magnet:?xt=urn:btih:{HASH}",
                    )
                ],
            },
        )
        service = self.service([adapter])

        result = await service.search_media(media, ("btbtla",))

        self.assertEqual(adapter.queries, ["九门"])
        self.assertEqual(adapter.sort_modes, ["published_desc"])
        self.assertEqual(adapter.seasons, [2])
        self.assertEqual(adapter.episodes, [30])
        self.assertIn("episode_exact", result.items[0].match_reasons)

    async def test_episode_range_does_not_suppress_later_exact_alias_result(self):
        media = IndexerMediaSearchRequest.create(
            title="九门",
            english_title="Mystic Nine",
            year=2026,
            media_type="tv",
            sort_mode="published_desc",
            season=2,
            episode=30,
        )
        range_item = item(
            "btbtla",
            "九门[第29-30集].Mystic.Nine.S02.2026.1080p",
            magnet=f"magnet:?xt=urn:btih:{HASH}",
        )
        exact_item = item(
            "btbtla",
            "九门[第30集].Mystic.Nine.S02.2026.1080p",
            magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef",
        )
        adapter = QueryAwareAdapter(
            "btbtla",
            {
                "九门": [range_item],
                "Mystic Nine": [exact_item],
            },
        )
        service = self.service([adapter])

        result = await service.search_media(media, ("btbtla",))

        self.assertEqual(adapter.queries, ["九门", "Mystic Nine"])
        self.assertEqual(adapter.seasons, [2, 2])
        self.assertEqual(adapter.episodes, [30, 30])
        self.assertIn("episode_exact", result.items[0].match_reasons)
        self.assertIn("episode_range", result.items[1].match_reasons)

    async def test_conflicting_episode_numbers_do_not_stop_automatic_alias_search(self):
        media = replace(IndexerMediaSearchRequest.create(
            title="薄雾车站", english_title="Mist Station", year=2020, media_type="tv", season=2, episode=15,
        ), auto_download=True)
        ambiguous = item("btbtla", "薄雾车站 2020 S02E03 第15集 1080p", magnet=f"magnet:?xt=urn:btih:{HASH}")
        exact = item("btbtla", "薄雾车站 2020 S02E15 1080p", magnet=f"magnet:?xt=urn:btih:{2:040x}")
        adapter = QueryAwareAdapter("btbtla", {"薄雾车站": [ambiguous], "Mist Station": [exact]})
        service = self.service([adapter])
        result = await service.search_media(media, ("btbtla",))

        self.assertEqual(adapter.queries, ["薄雾车站", "Mist Station"])
        self.assertEqual([entry.title for entry in result.items], [exact.title, ambiguous.title])
        self.assertIn("episode_exact", result.items[0].match_reasons)
        self.assertIn("episode_conflict", result.items[1].match_reasons)
        self.assertEqual([(entry["season"], entry["episode"]) for entry in search_payload(service, result)["items"]],
                         [(2, 15), (2, 3)])

    async def test_aliases_share_one_site_budget_instead_of_each_getting_full_timeout(
        self,
    ):
        media = IndexerMediaSearchRequest.create(
            title="本地标题",
            original_title="原題",
            aliases=["Romanized Alias", "English Alias"],
            media_type="tv",
        )
        adapter = SlowQueryAwareAdapter("nyaa", {}, delay=0.02)
        service = self.service(
            [adapter],
            site_timeout_seconds=0.03,
            total_timeout_seconds=0.2,
        )

        result = await service.search_media(media, ("nyaa",))

        self.assertEqual(adapter.queries, ["Romanized Alias", "原題"])
        self.assertTrue(result.partial)
        self.assertEqual(result.errors[0].code, "timeout")

    async def test_source_order_preserves_the_whole_native_page(self):
        rows = [item("btbtla", title, magnet=f"magnet:?xt=urn:btih:{n + 1:040x}")
                for n, title in enumerate(("Other 2020", "Demo 2026", "Demo 2026 4K"))]
        service = self.service([FakeAdapter("btbtla", rows)], max_results_per_site=2)
        result = await service.search_media(IndexerMediaSearchRequest.create(title="Demo", year=2026, sort_mode="source_order"))
        self.assertEqual([row.title for row in result.items], ["Other 2020", "Demo 2026", "Demo 2026 4K"])

    async def test_complete_native_page_is_preserved_in_results_and_cache(self):
        rows = [item("btbtla", f"Demo 2026 version{n}", magnet=f"magnet:?xt=urn:btih:{n + 1:040x}")
                for n in range(60)]
        adapter = FakeAdapter("btbtla", rows)
        service = self.service([adapter], max_results_per_site=40)
        request = IndexerMediaSearchRequest.create(title="Demo", year=2026)
        first = await service.search_media(request)
        cached = await service.search_media(request)
        self.assertTrue(cached.cached)
        for result in (first, cached):
            self.assertEqual({row.title for row in result.items}, {row.title for row in rows})
            self.assertEqual(result.site_collected_counts, {"btbtla": 60})
            self.assertEqual(result.site_truncated_counts, {"btbtla": 0})
            self.assertTrue(result.complete)
            self.assertFalse(result.partial)
            self.assertFalse(result.has_more)
            self.assertIsNone(result.site_page_states["btbtla"].next_page)
            self.assertEqual(result.errors, [])
            stored_titles = set()
            for row in result.items:
                assert row.result_id is not None
                stored_titles.add(self.store.get(row.result_id).title)
            self.assertEqual(stored_titles, {row.title for row in rows})
        cached.site_truncated_counts["btbtla"] = 999
        again = await service.search_media(request)
        self.assertEqual(again.site_truncated_counts["btbtla"], 0)
        self.assertEqual(adapter.calls, 1)

    async def test_progress_limit_does_not_truncate_the_final_native_page(self):
        rows = [item("btbtla", f"Demo {number}", magnet=f"magnet:?xt=urn:btih:{number + 1:040x}")
                for number in range(60)]
        adapter = FakeAdapter("btbtla")
        service = self.service([adapter], max_results_per_site=40)
        arrived, release = asyncio.Event(), asyncio.Event()
        frames = []

        async def search(request):
            report_page("btbtla", IndexerPage(rows, request.page, False, True, complete=False))
            await release.wait()
            return IndexerPage(rows, request.page, False, True)

        def observe(result):
            frames.append(result)
            arrived.set()

        with patch.object(adapter, "search", side_effect=search):
            task = asyncio.create_task(service.search("Demo", on_progress=observe))
            try:
                await asyncio.wait_for(arrived.wait(), 2)
                self.assertFalse(task.done())
                snapshot = frames[0]
                self.assertFalse(snapshot.complete)
                self.assertEqual(len(snapshot.items), 40)
                self.assertEqual(snapshot.site_collected_counts, {"btbtla": 60})
                self.assertEqual(snapshot.site_truncated_counts, {"btbtla": 20})
                release.set()
                final = await task
            finally:
                release.set()
                await task
        self.assertTrue(final.complete)
        self.assertEqual(len(final.items), 60)
        self.assertEqual(final.site_truncated_counts, {"btbtla": 0})
        self.assertLessEqual({row.result_id for row in snapshot.items}, {row.result_id for row in final.items})

    async def test_requested_sort_mode_controls_final_aggregate_order(self):
        newer = item(
            "nyaa",
            "Demo newer",
            magnet=f"magnet:?xt=urn:btih:{HASH}",
            seeders=1,
            published_at=datetime(2026, 7, 26, tzinfo=timezone.utc),
        )
        older_popular = item(
            "nyaa",
            "Demo older",
            magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef",
            seeders=999,
            published_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        service = self.service([FakeAdapter("nyaa", [older_popular, newer])])
        media = IndexerMediaSearchRequest.create(
            title="Demo",
            media_type="tv",
            sort_mode="published_desc",
        )

        result = await service.search_media(media, ("nyaa",))

        self.assertEqual(
            [entry.title for entry in result.items], ["Demo newer", "Demo older"]
        )

    async def test_alias_merge_preserves_all_candidates_in_requested_sort_order(self):
        older_relevant = IndexerItem(
            site_id="nyaa",
            site_name="NYAA",
            title="Target 2026",
            published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
            download_state="unavailable",
        )
        newer_downloadable = item(
            "nyaa",
            "Target alternate 2026",
            magnet=f"magnet:?xt=urn:btih:{HASH}",
            published_at=datetime(2026, 8, 26, tzinfo=timezone.utc),
        )
        adapter = QueryAwareAdapter(
            "nyaa",
            {
                "Alias": [older_relevant],
                "Target": [newer_downloadable],
            },
        )
        service = self.service([adapter], max_results_per_site=1)
        media = IndexerMediaSearchRequest.create(
            title="Target",
            aliases=["Alias"],
            year=2026,
            media_type="tv",
            sort_mode="published_desc",
        )

        result = await service.search_media(media, ("nyaa",))

        self.assertEqual(adapter.queries, ["Alias", "Target"])
        self.assertEqual(
            [entry.title for entry in result.items], [newer_downloadable.title, older_relevant.title]
        )

    def test_dedupe_and_sort_choose_the_same_stronger_identity(self):
        from app.indexers.ranking import rank_item
        media = IndexerMediaSearchRequest.create(title="起义", year=2026)
        candidates = [rank_item(item("btbtla", title, magnet=f"magnet:?xt=urn:btih:{HASH}"),
                               media=media, fallback_query="起义") for title in (
            "起义", "起义.The.Uprising.2026.2160p.WEB-DL.HDR.HEVC.DDP5.1.Atmos.SomeLongReleaseGroup",
        )]
        entries = [(0, n, entry) for n, entry in enumerate(candidates)]
        self.assertEqual(candidates[0].relevance_score, candidates[1].relevance_score)
        self.assertIs(IndexerService._deduplicate_candidates(entries)[0][2], candidates[1])
        self.assertIs(min(entries, key=lambda entry: candidate_sort_key(entry, "relevance_desc"))[2], candidates[1])

    async def test_explicit_episode_keeps_priority_over_series_premiere_year(self):
        # 剧集首播年不一定等于后续季发布年；不能用年份层级盖过明确季集匹配。
        releases = [
            item("btbtla", "Demo.2023.1080p", magnet=f"magnet:?xt=urn:btih:{1:040x}"),
            item("btbtla", "Demo.2026.S02E12.1080p", magnet=f"magnet:?xt=urn:btih:{2:040x}"),
        ]
        service = self.service([FakeAdapter("btbtla", releases)])
        media = IndexerMediaSearchRequest.create(title="Demo", year=2023, media_type="tv", season=2, episode=12)
        result = await service.search_media(media, ("btbtla",))
        self.assertEqual(result.items[0].title, "Demo.2026.S02E12.1080p")

    async def test_title_and_year_match_precedes_popular_unrelated_or_other_year(self):
        titles = ["环太平洋起义.2018.2160p", "起义.2024.1080p", "二二八起义.2026.1080p", "起义.2026.1080p"]
        for mode in ("relevance_desc", "published_desc", "seeders_desc", "size_desc"):
            with self.subTest(mode=mode):
                releases = [item("btbtla", title, magnet=f"magnet:?xt=urn:btih:{index + 1:040x}",
                                 seeders=10000 if index < 3 else 0,
                                 published_at=datetime(2026, 10, 5 if index < 3 else 1, tzinfo=timezone.utc))
                            for index, title in enumerate(titles)]
                service = self.service([FakeAdapter("btbtla", releases)], max_results_per_site=10)
                media = IndexerMediaSearchRequest.create(title="起义", year=2026, sort_mode=mode)
                result = await service.search_media(media, ("btbtla",))
                self.assertEqual(result.items[0].title, "起义.2026.1080p")
                self.assertEqual({entry.title for entry in result.items}, set(titles))

    async def test_episode_conflicts_stay_below_matching_ranges_even_when_newer(self):
        conflict = item(
            "btbtla",
            "九门[第30集].Mystic.Nine.S01.2026.1080p",
            magnet=f"magnet:?xt=urn:btih:{HASH}",
            published_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
        )
        matching = item(
            "btbtla",
            "九门[第29-30集].Mystic.Nine.S02.2026.1080p",
            magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef",
            published_at=datetime(2026, 8, 26, tzinfo=timezone.utc),
        )
        service = self.service([FakeAdapter("btbtla", [conflict, matching])])
        media = IndexerMediaSearchRequest.create(
            title="九门",
            year=2026,
            media_type="tv",
            sort_mode="published_desc",
            season=2,
            episode=30,
        )

        result = await service.search_media(media, ("btbtla",))

        self.assertEqual(
            [entry.title for entry in result.items], [matching.title, conflict.title]
        )

    async def test_site_failure_stays_visible_when_other_site_has_resources(self):
        service = self.service([
            FakeAdapter("btbtla", error=IndexerUnavailable("tls failed")),
            FakeAdapter("mikan", [item("mikan", "other site resource")]),
        ])
        result = await service.search("Demo", 1, ("btbtla", "mikan"))
        self.assertTrue(result.partial)
        self.assertEqual([error.site_id for error in result.errors], ["btbtla"])
        self.assertEqual([entry.title for entry in result.items], ["other site resource"])
        self.assertEqual(result.sites_succeeded, ("mikan",))

    async def test_magnet_infohash_dedupe_keeps_the_richer_cross_site_result(self):
        first = item(
            "nyaa",
            "first",
            magnet=f"magnet:?dn=one&xt=urn:btih:{HASH.upper()}",
            seeders=1,
        )
        duplicate = item(
            "mikan",
            "duplicate",
            magnet=f"magnet:?xt=urn:btih:{HASH}&dn=two",
            seeders=999,
        )
        unique = item(
            "mikan",
            "unique",
            magnet="magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef",
        )
        service = self.service(
            [FakeAdapter("nyaa", [first]), FakeAdapter("mikan", [duplicate, unique])]
        )

        result = await service.search("Frieren", 1, ("nyaa", "mikan"))

        self.assertEqual(
            [entry.title for entry in result.items], ["duplicate", "unique"]
        )
        self.assertEqual(result.site_item_counts, {"nyaa": 1, "mikan": 2})
        self.assertEqual(result.site_visible_counts, {"nyaa": 0, "mikan": 2})

    def test_alias_merge_upgrades_duplicate_to_richer_downloadable_representation(self):
        detail_url = "https://www.btbtlb.com/tdown/123.htm"
        first = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="九门 第30集",
            detail_url=detail_url,
            download_state="resolvable",
            download_kinds=("torrent",),
        )
        richer = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="九门 第30集 S02E30",
            detail_url=detail_url,
            seeders=20,
            magnet=f"magnet:?xt=urn:btih:{HASH}",
            download_state="ready",
            download_kinds=("magnet", "torrent"),
        )

        merged = IndexerService._merge_plan_items([first], [richer])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].title, richer.title)
        self.assertEqual(merged[0].download_state, "ready")

    def test_alias_merge_prefers_more_relevant_actionable_duplicate_over_ready_state(
        self,
    ):
        detail_url = "https://www.btbtlb.com/tdown/456.htm"
        relevant = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="九门 第29-30集 S02",
            detail_url=detail_url,
            relevance_score=96,
            download_state="resolvable",
            download_kinds=("torrent",),
        )
        less_relevant = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="九门 第30集 S01",
            detail_url=detail_url,
            relevance_score=52,
            magnet=f"magnet:?xt=urn:btih:{HASH}",
            download_state="ready",
            download_kinds=("magnet",),
        )

        merged = IndexerService._merge_plan_items([relevant], [less_relevant])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].title, relevant.title)
        self.assertEqual(merged[0].download_state, "resolvable")

    async def test_provider_search_slot_wait_does_not_consume_site_timeout(self):
        adapter = SlotDelayedAdapter(
            "btbtla",
            [item("btbtla", "paced", magnet=f"magnet:?xt=urn:btih:{HASH}")],
            slot_delay=0.05,
        )
        service = self.service(
            [adapter],
            site_timeout_seconds=0.01,
            total_timeout_seconds=0.2,
        )

        result = await service.search("paced", 1, ("btbtla",))

        self.assertEqual(adapter.slot_calls, 1)
        self.assertEqual([entry.title for entry in result.items], ["paced"])
        self.assertEqual(result.errors, [])

    async def test_provider_timeout_overhead_preserves_primary_site_budget(self):
        adapter = TimeoutOverheadAdapter(
            "btbtla",
            [item("btbtla", "bounded detail request", magnet=f"magnet:?xt=urn:btih:{HASH}")],
            delay=0.02,
            overhead_seconds=0.02,
        )
        service = self.service(
            [adapter],
            site_timeout_seconds=0.01,
            total_timeout_seconds=0.1,
        )

        result = await service.search("fallback", 1, ("btbtla",))

        self.assertEqual([entry.title for entry in result.items], ["bounded detail request"])
        self.assertEqual(result.errors, [])

    async def test_provider_timeout_overhead_extends_total_search_budget(self):
        adapter = TimeoutOverheadAdapter(
            "btbtla",
            [item("btbtla", "mirror fallback", magnet=f"magnet:?xt=urn:btih:{HASH}")],
            delay=0.02,
            overhead_seconds=0.04,
        )
        service = self.service(
            [adapter],
            site_timeout_seconds=0.01,
            total_timeout_seconds=0.005,
        )

        result = await service.search("fallback", 1, ("btbtla",))

        self.assertEqual([entry.title for entry in result.items], ["mirror fallback"])
        self.assertEqual(result.errors, [])

    async def test_site_timeout_and_total_timeout_preserve_completed_results(self):
        fast = FakeAdapter("nyaa", [item("nyaa", "fast")], delay=0.01)
        slow = FakeAdapter("mikan", [item("mikan", "slow")], delay=0.3)
        service = self.service(
            [fast, slow], site_timeout_seconds=0.5, total_timeout_seconds=0.05
        )

        result = await service.search("Frieren", 1, ("nyaa", "mikan"))

        self.assertEqual([entry.title for entry in result.items], ["fast"])
        self.assertEqual(result.sites_succeeded, ("nyaa",))
        self.assertEqual(result.errors[0].site_id, "mikan")
        self.assertEqual(result.errors[0].code, "timeout")

    async def test_max_concurrency_is_enforced(self):
        tracker = {"active": 0, "maximum": 0}
        adapters = [
            FakeAdapter(
                f"site{i}", [item(f"site{i}", str(i))], delay=0.02, tracker=tracker
            )
            for i in range(4)
        ]
        service = self.service(adapters, max_concurrency=2, max_results_per_site=1)

        result = await service.search(
            "query", 1, tuple(adapter.site_id for adapter in adapters)
        )

        self.assertEqual(len(result.items), 4)
        self.assertEqual(tracker["maximum"], 2)

    async def test_same_sites_and_query_share_cache_across_manual_and_agent_scopes(self):
        adapter = FakeAdapter(
            "nyaa", [item("nyaa", "shared", magnet=f"magnet:?xt=urn:btih:{HASH}")]
        )
        service = self.service([adapter], enabled_site_ids=("nyaa",))

        manual = await service.search("shared query", 1, ("nyaa",), scope="manual")
        agent = await service.search("shared query", 1, ("nyaa",), scope="agent")

        self.assertFalse(manual.cached)
        self.assertTrue(agent.cached)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(manual.items[0].site_id, agent.items[0].site_id)

    async def test_cache_does_not_mix_different_selected_source_ranges(self):
        nyaa = FakeAdapter("nyaa", [item("nyaa", "manual hit")])
        aipan = FakeAdapter("aipan", [item("aipan", "agent-only hit")])
        service = self.service([nyaa, aipan], enabled_site_ids=("nyaa",))

        manual = await service.search("same title")
        agent = await service.search("same title", scope="agent")

        self.assertEqual(manual.sites_attempted, ("nyaa",))
        self.assertFalse(agent.cached)
        self.assertEqual(agent.sites_attempted, ("nyaa", "aipan"))
        self.assertEqual({row.site_id for row in agent.items}, {"nyaa", "aipan"})
        self.assertEqual((nyaa.calls, aipan.calls), (2, 1))

    async def test_manual_scope_rejects_agent_only_source_but_agent_scope_can_search_it(self):
        adapter = FakeAdapter("aipan", [item("aipan", "Agent source")])
        service = self.service([adapter], enabled_site_ids=("aipan",))

        with self.assertRaises(IndexerValidationError):
            await service.search("query", 1, ("aipan",), scope="manual")
        result = await service.search("query", 1, ("aipan",), scope="agent")

        self.assertEqual(result.sites_attempted, ("aipan",))
        self.assertEqual(adapter.calls, 1)

    async def test_agent_can_use_ordinary_source_when_manual_selection_is_empty(self):
        adapter = FakeAdapter("nyaa", [item("nyaa", "Ordinary source")])
        service = self.service([adapter], enabled_site_ids=())

        with self.assertRaises(IndexerValidationError):
            await service.search("query", 1, ("nyaa",), scope="manual")
        result = await service.search("query", 1, ("nyaa",), scope="agent")

        self.assertEqual(result.sites_attempted, ("nyaa",))
        self.assertEqual(adapter.calls, 1)

    async def test_sukebei_requires_explicit_authorization_for_agent_scope(self):
        adapter = FakeAdapter("sukebei", [item("sukebei", "Adult source")])
        denied = self.service([adapter], enabled_site_ids=(), sukebei_authorized=False)
        with self.assertRaises(IndexerValidationError):
            await denied.search("query", 1, ("sukebei",), scope="agent")

        authorized = self.service(
            [adapter], enabled_site_ids=(), sukebei_authorized=True
        )
        result = await authorized.search("query", 1, ("sukebei",), scope="agent")

        self.assertEqual(result.sites_attempted, ("sukebei",))

    async def test_page_disable_keeps_agent_search_and_existing_result_resolution(self):
        adapter = FakeAdapter("nyaa")
        service = self.service([adapter], enabled_site_ids=("nyaa",))
        stored_id = self.store.put(
            IndexerItem(
                site_id="nyaa", site_name="Nyaa", title="Stored",
                detail_url="https://example.test/resource",
                download_state="resolvable", download_kinds=("magnet",),
            )
        )

        with patch.dict(os.environ, {"INDEXER_SEARCH_ENABLED": "0"}):
            result = await service.search("query", scope="agent")
            self.assertEqual(result.sites_succeeded, ("nyaa",))
            self.assertEqual(service.get_result(stored_id, scope="agent").title, "Stored")
            _, resolved = await _resolve(service, stored_id, scope="agent")
            self.assertEqual(resolved.kind, "magnet")

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(len(adapter.resolve_calls), 1)

    async def test_existing_result_resolution_uses_current_scope_not_creation_scope(self):
        ordinary = FakeAdapter("nyaa")
        agent_only = FakeAdapter("aipan")
        service = self.service(
            [ordinary, agent_only], enabled_site_ids=()
        )
        old_manual_result = self.store.put(
            IndexerItem(
                site_id="nyaa", site_name="Nyaa", title="Old manual candidate",
                detail_url="https://example.test/old",
                download_state="resolvable", download_kinds=("magnet",),
            )
        )
        agent_only_result = self.store.put(
            IndexerItem(
                site_id="aipan", site_name="爱盼", title="Agent candidate",
                detail_url="https://example.test/agent",
                download_state="resolvable", download_kinds=("magnet",),
            )
        )

        stored, resolved = await _resolve(
            service, old_manual_result, scope="agent"
        )
        self.assertEqual(stored.title, "Old manual candidate")
        self.assertEqual(resolved.kind, "magnet")
        with self.assertRaises(HttpSecurityError):
            await _resolve(service, old_manual_result, scope="manual")

        stored, resolved = await _resolve(
            service, agent_only_result, scope="agent"
        )
        self.assertEqual(stored.site_id, "aipan")
        self.assertEqual(resolved.kind, "magnet")
        with self.assertRaises(HttpSecurityError):
            await _resolve(service, agent_only_result, scope="manual")

    async def test_short_cache_skips_providers_then_expires(self):
        adapter = FakeAdapter("nyaa", [item("nyaa", "one")])
        service = self.service([adapter])

        first = await service.search("Frieren", 1, ("nyaa",))
        second = await service.search("  Frieren  ", 1, ("nyaa",))
        self.now += timedelta(seconds=31)
        third = await service.search("Frieren", 1, ("nyaa",))

        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertFalse(third.cached)
        self.assertEqual(adapter.calls, 2)

    async def test_cache_ttl_depends_on_result_health(self):
        healthy = FakeAdapter("nyaa", [item("nyaa", "hit")])
        healthy_service = self.service([healthy], cache_ttl_seconds=60)
        await healthy_service.search("healthy", 1, ("nyaa",))
        self.now += timedelta(seconds=31)
        healthy_cached = await healthy_service.search("healthy", 1, ("nyaa",))
        self.assertTrue(healthy_cached.cached)
        self.assertEqual(healthy.calls, 1)

        self.now = datetime(2026, 7, 26, 13, 0, tzinfo=timezone.utc)
        empty = FakeAdapter("nyaa", [])
        empty_service = self.service([empty], cache_ttl_seconds=60)
        await empty_service.search("empty", 1, ("nyaa",))
        self.now += timedelta(seconds=31)
        empty_expired = await empty_service.search("empty", 1, ("nyaa",))
        self.assertFalse(empty_expired.cached)
        self.assertEqual(empty.calls, 2)

        self.now = datetime(2026, 7, 26, 14, 0, tzinfo=timezone.utc)
        partial_good = FakeAdapter("nyaa", [item("nyaa", "partial hit")])
        partial_bad = FakeAdapter("mikan", error=IndexerUnavailable("temporary"))
        partial_service = self.service(
            [partial_good, partial_bad], cache_ttl_seconds=60
        )
        await partial_service.search("partial", 1, ("nyaa", "mikan"))
        self.now += timedelta(seconds=16)
        partial_expired = await partial_service.search("partial", 1, ("nyaa", "mikan"))
        self.assertFalse(partial_expired.cached)
        self.assertEqual(partial_good.calls, 2)
        self.assertEqual(partial_bad.calls, 2)

    async def test_empty_partial_results_are_not_cached(self):
        adapter = FakeAdapter("nyaa", error=IndexerUnavailable("temporary"))
        service = self.service([adapter], cache_ttl_seconds=60)

        first = await service.search("failure", 1, ("nyaa",))
        second = await service.search("failure", 1, ("nyaa",))

        self.assertFalse(first.cached)
        self.assertFalse(second.cached)
        self.assertEqual(adapter.calls, 2)

    async def test_has_more_reflects_provider_pages_and_survives_cache_hits(self):
        adapter = FakeAdapter("nyaa", [item("nyaa", "one")], has_more=False)
        service = self.service([adapter])

        first = await service.search("Frieren", 1, ("nyaa",))
        cached = await service.search("Frieren", 1, ("nyaa",))

        self.assertIs(first.has_more, False)
        self.assertIs(cached.has_more, False)

    async def test_empty_alias_pages_preserve_known_pagination_and_completion(self):
        request = IndexerMediaSearchRequest.create(title="演示", english_title="Demo")
        for has_more in (True, False):
            with self.subTest(has_more=has_more):
                adapter = FakeAdapter("btbtla")
                service = self.service([adapter])
                with patch.object(adapter, "search", side_effect=[
                    IndexerPage([], 1, has_more, True), IndexerPage([], 1, False, True),
                ]) as search:
                    result = await service.search_media(request, ("btbtla",))
                state = result.site_page_states["btbtla"]
                self.assertEqual([call.args[0].query for call in search.call_args_list], ["演示", "Demo"])
                self.assertEqual(result.items, [])
                self.assertIs(result.has_more, has_more)
                self.assertIs(state.has_more, has_more)
                self.assertEqual(state.next_page, 2 if has_more else None)
                self.assertTrue(state.pagination_supported)
                self.assertEqual(result.sites_succeeded, ("btbtla",))
                self.assertFalse(result.errors)
                self.assertFalse(result.partial)
                self.assertTrue(result.complete)

    async def test_alias_failure_preserves_known_empty_page_and_errors(self):
        request = IndexerMediaSearchRequest.create(title="演示", english_title="Demo")
        earlier_error = IndexerProviderError("btbtla", "coverage_limited", "仅检索部分候选")
        for first_page in (None, IndexerPage([], 1, True, True),
                           IndexerPage([], 1, True, True, errors=(earlier_error,))):
            with self.subTest(first_page=first_page):
                adapter = FakeAdapter("btbtla")
                service = self.service([adapter])
                responses = ([first_page] if first_page is not None else []) + [IndexerUnavailable("alias failed")]
                with patch.object(adapter, "search", side_effect=responses):
                    result = await service.search_media(request, ("btbtla",))
                state = result.site_page_states["btbtla"]
                self.assertEqual(result.items, [])
                self.assertIs(result.has_more, first_page is not None)
                self.assertIs(state.has_more, True if first_page is not None else None)
                self.assertEqual(state.next_page, 2 if first_page is not None else None)
                expected_errors = {"unavailable"} | ({"coverage_limited"} if first_page and first_page.errors else set())
                self.assertEqual({error.code for error in result.errors}, expected_errors)
                self.assertEqual(result.sites_succeeded, ())
                self.assertTrue(result.partial)
                self.assertTrue(result.complete)

    async def test_media_continuation_reads_both_open_aliases_after_site_narrowing(self):
        first, alternate = "Harbor Lights", "Harbour Lantern"
        request = IndexerMediaSearchRequest.create(title=alternate, original_title=first, year=2024)
        adapter = FakeAdapter("nyaa")
        service = self.service([adapter, FakeAdapter("mikan")])
        def candidate(title, number):
            return item("nyaa", title, magnet=f"magnet:?xt=urn:btih:{number:040x}")

        calls = []
        outage = True
        async def read(query):
            calls.append((query.query, query.page))
            if query.page == 1:
                row = candidate("Harbor Lights 2020 2160p", 11) if query.query == first else candidate("Harbour Lantern 2024 2160p", 21)
                return IndexerPage([row], 1, True, True)
            if query.query == alternate and outage:
                raise IndexerUnavailable("fixture second alias unavailable")
            row = candidate("Harbor Lights 2024 1080p", 12) if query.query == first else candidate("Harbour Lantern 2024 720p", 22)
            return IndexerPage([row], 2, False, True)

        with patch.object(adapter, "search", side_effect=read):
            initial = await service.search_media(request)
            self.assertEqual(initial.site_page_states["nyaa"].next_page, 2)
            second = replace(request, page=2)
            partial = await service.search_media(second, ("nyaa",))
            self.assertTrue(partial.partial)
            self.assertIsNone(partial.site_page_states["nyaa"].has_more)
            self.assertEqual([entry.title for entry in partial.items], ["Harbor Lights 2024 1080p"])
            outage = False
            recovered = await service.search_media(second, ("nyaa",), retry=True)

        self.assertEqual(calls, [(first, 1), (alternate, 1), (first, 2), (alternate, 2), (first, 2), (alternate, 2)])
        self.assertFalse(recovered.partial)
        self.assertIs(recovered.site_page_states["nyaa"].has_more, False)
        self.assertCountEqual([row.title for row in recovered.items], ["Harbor Lights 2024 1080p", "Harbour Lantern 2024 720p"])

    async def test_hard_picture_format_changes_alias_coverage_and_cache_identity(self):
        first, alternate = "Harbor Lights", "Harbour Lantern"
        request = IndexerMediaSearchRequest.create(title=first, original_title=alternate, year=2024)
        adapter = QueryAwareAdapter("mikan", {
            first: [item("mikan", "Harbor Lights 2024 1080p HDR10", magnet=f"magnet:?xt=urn:btih:{1:040x}")],
            alternate: [item("mikan", "Harbour Lantern 2024 2160p SDR", magnet=f"magnet:?xt=urn:btih:{2:040x}")],
        })
        service = self.service([adapter])
        unrestricted = await service.search_media(request, ("mikan",), scope="agent")
        self.assertEqual(adapter.queries, [first])
        self.assertEqual(len(unrestricted.items), 1)
        quality = {"dynamic_range": "SDR"}
        restricted = await service.search_media(request, ("mikan",), scope="agent", technical_filters=quality)
        self.assertCountEqual([row.title for row in restricted.items], [
            "Harbor Lights 2024 1080p HDR10", "Harbour Lantern 2024 2160p SDR",
        ])
        self.assertEqual(adapter.queries, [first, first, alternate])
        self.assertTrue((await service.search_media(request, ("mikan",), scope="agent", technical_filters=quality)).cached)
        self.assertEqual(adapter.queries, [first, first, alternate])

    async def test_has_more_is_true_when_any_successful_provider_has_more(self):
        rows = [item("nyaa", f"Demo {number}", magnet=f"magnet:?xt=urn:btih:{number:040x}")
                for number in range(1, 64)]
        for media in (False, True):
            with self.subTest(media=media):
                first = FakeAdapter("nyaa")
                second = FakeAdapter("mikan", [item("mikan", "other work")])
                service = self.service([first, second])

                async def read(page):
                    if media:
                        return await service.search_media(IndexerMediaSearchRequest.create(title="Demo", page=page))
                    return await service.search("Demo", page)

                with patch.object(first, "search", side_effect=[
                    IndexerPage(rows[:60], 1, True, True),
                    IndexerPage(rows[60:61], 2, True, True),
                    IndexerPage(rows[61:], 3, False, True),
                ]) as search:
                    result = await read(1)
                    self.assertEqual(tuple(site for site, state in result.site_page_states.items() if state.has_more), ("nyaa",))
                    following = await read(result.site_page_states["nyaa"].next_page)
                    last = await read(following.site_page_states["nyaa"].next_page)
                    empty = await read(4)
                self.assertTrue(result.has_more)
                self.assertEqual([len(page.items) for page in (result, following, last, empty)], [61, 1, 2, 0])
                self.assertEqual(len({row.title for page in (result, following, last) for row in page.items}), 64)
                self.assertFalse(last.has_more or empty.has_more)
                for number, page in enumerate((result, following, last, empty), 1):
                    self.assertEqual(page.sites_attempted, ("nyaa", "mikan"))
                    self.assertEqual(page.sites_succeeded, ("nyaa", "mikan"))
                    self.assertEqual(page.site_truncated_counts, {"nyaa": 0, "mikan": 0})
                    self.assertEqual(page.site_page_states["mikan"].requested_page, number)
                    self.assertFalse(page.site_page_states["mikan"].has_more)
                    self.assertTrue(page.complete)
                    self.assertFalse(page.partial)
                self.assertEqual(following.site_attempt_counts["mikan"], 0)
                self.assertEqual(empty.site_attempt_counts, {"nyaa": 0, "mikan": 0})
                self.assertEqual([call.args[0].page for call in search.call_args_list], [1, 2, 3])
                self.assertEqual(second.calls, 1)

    async def test_paging_retries_failed_unknown_partial_and_truncated_sources(self):
        for reason in ("unknown", "partial", "incomplete", "truncated"):
            with self.subTest(reason=reason):
                healthy = FakeAdapter("nyaa", [item("nyaa", "Demo")], has_more=True)
                retry = FakeAdapter("mikan")
                service = self.service([healthy, retry])
                first_page = IndexerPage([item("mikan", "Demo first")], 1, False, True)
                if reason == "unknown":
                    first_page = IndexerUnavailable("temporary")
                elif reason == "partial":
                    first_page.errors = (IndexerProviderError("mikan", "coverage_limited", "partial page"),)
                elif reason == "incomplete":
                    first_page.complete = False
                else:
                    first_page.total_items = 10
                with patch.object(retry, "search", side_effect=[
                    first_page, IndexerPage([item("mikan", "Demo recovered")], 2, False, True),
                ]) as search:
                    previous = await service.search("Demo", 1)
                    if reason == "unknown":
                        self.assertIsNone(previous.site_page_states["mikan"].has_more)
                    current = await service.search("Demo", 2)
                self.assertEqual(search.await_count, 2)
                self.assertIn("Demo recovered", [row.title for row in current.items])
                self.assertFalse(current.partial)

    async def test_paging_requires_same_query_sites_plan_and_immediate_previous_page(self):
        for change in ("query", "sites", "plan", "missing_page"):
            with self.subTest(change=change):
                adapter = FakeAdapter("nyaa", [item("nyaa", "Demo")])
                service = self.service([adapter, FakeAdapter("mikan")])
                request = IndexerMediaSearchRequest.create(title="Demo")
                await service.search_media(request)
                if change == "query":
                    request = IndexerMediaSearchRequest.create(title="Other", page=2)
                else:
                    request = IndexerMediaSearchRequest.create(title="Demo", page=3 if change == "missing_page" else 2)
                if change == "plan":
                    with patch("app.indexers.service.build_site_queries", return_value=("Changed",)):
                        current = await service.search_media(request)
                else:
                    current = await service.search_media(request, ("nyaa",) if change == "sites" else None)
                self.assertEqual(adapter.calls, 2)
                self.assertFalse(current.cached)
                self.assertEqual(len(current.items), 1)

    async def test_paging_does_not_extend_previous_page_expiry(self):
        first = FakeAdapter("nyaa", [item("nyaa", "Demo")], has_more=True)
        second = FakeAdapter("mikan")
        service = self.service([first, second])
        await service.search("Demo", 1)
        self.now += timedelta(seconds=20)
        await service.search("Demo", 2)
        self.assertEqual(second.calls, 1)
        self.now += timedelta(seconds=10)
        await service.search("Demo", 3)
        self.assertEqual((first.calls, second.calls), (3, 2))

    async def test_page_100_never_reports_more_even_if_provider_has_next_page(self):
        adapter = FakeAdapter("nyaa", [item("nyaa", "one")], has_more=True)
        service = self.service([adapter])

        result = await service.search("Frieren", 100, ("nyaa",))

        self.assertIs(result.has_more, False)

    async def test_resolve_uses_only_opaque_stored_result_and_registered_adapter(self):
        deferred = IndexerItem(
            site_id="btbtla",
            site_name="BTBtla",
            title="Frieren",
            detail_url="https://www.btbtlb.com/detail/frieren",
            download_state="resolvable",
            download_kinds=("magnet",),
        )
        adapter = FakeAdapter("btbtla", [deferred])
        service = self.service([adapter])
        search = await service.search("Frieren", 1, ("btbtla",))

        assert search.items[0].result_id is not None
        resolved = await service.resolve(search.items[0].result_id)

        self.assertEqual(resolved.kind, "magnet")
        self.assertEqual(len(adapter.resolve_calls), 1)
        self.assertEqual(
            adapter.resolve_calls[0].detail_url, "https://www.btbtlb.com/detail/frieren"
        )
        self.assertIsNone(adapter.resolve_calls[0].result_id)

    async def test_resolve_rejects_disabled_stored_provider_without_calling_adapter(
        self,
    ):
        adapter = FakeAdapter("btbtla", default_enabled=False)
        stored_id = self.store.put(
            IndexerItem(
                site_id="btbtla",
                site_name="btbtla",
                title="Frieren",
                detail_url="https://btbtlb.com/tdown/123.html",
                download_state="resolvable",
                download_kinds=("torrent",),
            )
        )
        service = self.service([adapter])

        with self.assertRaises(HttpSecurityError):
            await service.resolve(stored_id)
        self.assertEqual(adapter.resolve_calls, [])

    async def test_resolve_masks_provider_domain_error_detail(self):
        adapter = FakeAdapter(
            "btbtla",
            resolve_error=IndexerUnavailable("secret upstream detail must not leak"),
        )
        stored_id = self.store.put(
            IndexerItem(
                site_id="btbtla",
                site_name="BTBtla",
                title="Frieren",
                detail_url="https://www.btbtlb.com/detail.htm",
                download_state="resolvable",
                download_kinds=("magnet",),
            )
        )
        service = self.service([adapter])

        with self.assertRaises(IndexerUnavailable) as caught:
            await service.resolve(stored_id)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(str(caught.exception), "索引站点暂不可用")

    async def test_resolve_masks_unexpected_provider_exception(self):
        adapter = FakeAdapter(
            "btbtla", resolve_error=RuntimeError("secret upstream URL must not leak")
        )
        stored_id = self.store.put(
            IndexerItem(
                site_id="btbtla",
                site_name="BTBtla",
                title="Frieren",
                detail_url="https://www.btbtlb.com/detail.htm",
                download_state="resolvable",
                download_kinds=("magnet",),
            )
        )
        service = self.service([adapter])

        with self.assertRaises(IndexerUnavailable) as caught:
            await service.resolve(stored_id)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(caught.exception.public_message, "索引站点暂不可用")

    async def test_rate_limited_site_cools_down_immediately(self):
        """限流站点继续重试只会触发更严格封锁，首个失败即进入冷却。"""
        adapter = FakeAdapter("nyaa", error=IndexerRateLimited("slow down"))
        service = self.service([adapter], breaker_cooldown_seconds=300)

        started, release = asyncio.Event(), asyncio.Event()
        search = adapter.search

        async def search_with_pending_success(request):
            if request.query == "already-running":
                started.set()
                await release.wait()
                return IndexerPage([item("nyaa", "late success")], request.page, False, True)
            return await search(request)

        with patch.object(adapter, "search", side_effect=search_with_pending_success) as provider:
            pending = asyncio.create_task(service.search("already-running", 1, ("nyaa",)))
            try:
                await asyncio.wait_for(started.wait(), 1)
                limited = await service.search("rate-0", 1, ("nyaa",))
                self.assertEqual(limited.errors[0].code, "rate_limited")
                cooled = await service.search("rate-1", 1, ("nyaa",))
                self.assertEqual(cooled.errors[0].message, "索引站点请求过于频繁，已暂时冷却")
                release.set()
                late_success = await asyncio.wait_for(pending, 1)
                self.assertEqual([entry.title for entry in late_success.items], ["late success"])
                still_cooled = await service.search("rate-2", 1, ("nyaa",))
                self.assertEqual(still_cooled.errors[0].message, cooled.errors[0].message)
                self.assertEqual(provider.await_count, 2)
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)
        self.now += timedelta(seconds=301)
        adapter.error = None
        adapter.items = [item("nyaa", "recovered")]
        recovered = await service.search("rate-3", 1, ("nyaa",))
        self.assertEqual([entry.title for entry in recovered.items], ["recovered"])

    async def test_security_error_site_cools_down_immediately(self):
        adapter = FakeAdapter("btbtla", error=HttpSecurityError("challenge"))
        service = self.service([adapter], breaker_cooldown_seconds=300)

        await service.search("sec-0", 1, ("btbtla",))
        cooled = await service.search("sec-1", 1, ("btbtla",))

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(cooled.errors[0].code, "security_error")
        self.assertEqual(cooled.errors[0].message, "上游地址未通过安全校验，已暂时冷却")

    async def test_search_queued_before_rate_limit_waits_for_recovery(self):
        started, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class QueuedAdapter(FakeAdapter):
            async def wait_for_search_slot(self, request):
                if request.query == "Queued":
                    queued.set()

            async def search(self, request):
                self.calls += 1
                if request.query == "Limited":
                    started.set()
                    await release.wait()
                    raise IndexerRateLimited("slow down")
                return IndexerPage(self.items, request.page, False, True)

        adapter = QueuedAdapter("nyaa", [item("nyaa", "Queued recovered")])
        service = self.service([adapter], max_concurrency=1, site_timeout_seconds=2, total_timeout_seconds=3)
        request = IndexerMediaSearchRequest.create(title="Queued")
        first = asyncio.create_task(service.search("Limited"))
        second = None
        try:
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(service.search_media(request, retry=True))
            await asyncio.wait_for(queued.wait(), 1)
            release.set()
            limited, blocked = await asyncio.wait_for(asyncio.gather(first, second), 1)
            self.assertEqual([error.code for error in limited.errors], ["rate_limited"])
            self.assertEqual([error.code for error in blocked.errors], ["rate_limited"])
            self.assertEqual(blocked.site_attempt_counts, {"nyaa": 0})
            self.assertFalse(blocked.site_page_states["nyaa"].coverage_complete)
            self.assertEqual(adapter.calls, 1)

            self.now += timedelta(seconds=301)
            recovered = await service.search_media(request, retry=True)
            self.assertEqual([entry.title for entry in recovered.items], ["Queued recovered"])
            self.assertEqual(recovered.site_attempt_counts, {"nyaa": 1})
            self.assertFalse(recovered.cached)
            self.assertEqual(adapter.calls, 2)
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
            await service.aclose()

    async def test_late_transient_failure_does_not_remove_active_rate_limit(self):
        started, release = asyncio.Event(), asyncio.Event()

        class LateFailureAdapter(FakeAdapter):
            async def search(self, request):
                if request.query == "late":
                    self.calls += 1
                    started.set()
                    await release.wait()
                    raise IndexerUnavailable("older request failed")
                return await super().search(request)

        adapter = LateFailureAdapter("nyaa", error=IndexerRateLimited("slow down"))
        service = self.service([adapter], site_timeout_seconds=2, total_timeout_seconds=3)
        pending = asyncio.create_task(service.search("late"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            limited = await service.search("limited")
            self.assertEqual([error.code for error in limited.errors], ["rate_limited"])
            release.set()
            late = await asyncio.wait_for(pending, 1)
            self.assertEqual([error.code for error in late.errors], ["unavailable"])

            cooled = await service.search("during cooldown")
            self.assertEqual([error.code for error in cooled.errors], ["rate_limited"])
            self.assertEqual(cooled.site_attempt_counts, {"nyaa": 0})
            self.assertEqual(adapter.calls, 2)
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await service.aclose()

    async def test_transient_unavailable_still_needs_threshold(self):
        adapter = FakeAdapter("mikan", error=IndexerUnavailable("blip"))
        service = self.service([adapter], breaker_cooldown_seconds=300)

        await service.search("u-0", 1, ("mikan",))
        await service.search("u-1", 1, ("mikan",))

        # 普通不可用属于可能瞬时的故障，未达阈值前仍应继续尝试。
        self.assertEqual(adapter.calls, 2)

    async def test_provider_circuit_opens_after_three_failures_and_recovers_after_cooldown(
        self,
    ):
        adapter = FakeAdapter("nyaa", error=IndexerUnavailable("temporary"))
        service = self.service([adapter], breaker_cooldown_seconds=300)

        for index in range(3):
            result = await service.search(f"failure-{index}", 1, ("nyaa",))
            self.assertTrue(result.partial)
        opened = await service.search("failure-open", 1, ("nyaa",))

        self.assertEqual(adapter.calls, 3)
        self.assertEqual(opened.errors[0].message, "索引站点连续失败，已暂时冷却")
        self.now += timedelta(seconds=301)
        adapter.error = None
        adapter.items = [item("nyaa", "recovered")]
        recovered = await service.search("recovered", 1, ("nyaa",))
        self.assertEqual(adapter.calls, 4)
        self.assertEqual([entry.title for entry in recovered.items], ["recovered"])

    async def test_unknown_or_disabled_site_is_rejected_before_search(self):
        disabled = FakeAdapter("sukebei", default_enabled=False)
        service = self.service([disabled])

        with self.assertRaisesRegex(IndexerValidationError, "unknown or disabled"):
            await service.search("query", 1, ("missing",))
        with self.assertRaisesRegex(IndexerValidationError, "unknown or disabled"):
            await service.search("query", 1, ("sukebei",))
        self.assertEqual(disabled.calls, 0)

    async def test_ranking_clusters_and_page_state_are_exposed(self):
        first = item(
            "nyaa",
            "[A] Frieren S01E01 1080p",
            magnet="magnet:?xt=urn:btih:" + "1" * 40,
            seeders=2,
        )
        second = item(
            "mikan",
            "[B] Frieren S01E01 WEB-DL",
            magnet="magnet:?xt=urn:btih:" + "2" * 40,
            seeders=20,
        )
        unrelated = item(
            "nyaa",
            "Unrelated Release",
            magnet="magnet:?xt=urn:btih:" + "3" * 40,
            seeders=999,
        )
        nyaa = FakeAdapter("nyaa", [unrelated, first], has_more=True)
        mikan = FakeAdapter("mikan", [second])
        service = self.service([nyaa, mikan])
        media = IndexerMediaSearchRequest.create(
            title="Frieren", year=2026, media_type="tv"
        )

        result = await service.search_media(media, ("nyaa", "mikan"))

        self.assertNotEqual(result.items[0].title, "Unrelated Release")
        clustered = [entry for entry in result.items if "Frieren" in entry.title]
        self.assertEqual(len(clustered), 2)
        self.assertEqual(clustered[0].cluster_id, clustered[1].cluster_id)
        self.assertEqual(clustered[0].cluster_size, 2)
        self.assertIn("title_contains", clustered[0].match_reasons)
        self.assertTrue(result.site_page_states["nyaa"].has_more)
        self.assertEqual(result.site_page_states["nyaa"].next_page, 2)
        self.assertFalse(result.site_page_states["mikan"].has_more)

    async def test_same_service_can_search_from_independent_event_loops(self):
        # 验证不同 loop 不共享 in-flight Future，而不是验证线程池冷启动速度。
        # barrier 保证两次调用确实重叠；业务期限应覆盖这段同步等待。
        barrier = threading.Barrier(2, timeout=5)
        adapter = CrossLoopAdapter("nyaa", [item("nyaa", "Frieren")], barrier)
        service = self.service([adapter], site_timeout_seconds=10, total_timeout_seconds=12)

        def run_search():
            return asyncio.run(service.search("Frieren", 1, ("nyaa",)))

        first, second = await asyncio.gather(
            asyncio.to_thread(run_search),
            asyncio.to_thread(run_search),
        )

        self.assertEqual(adapter.calls, 2)
        self.assertEqual([entry.title for entry in first.items], ["Frieren"])
        self.assertEqual([entry.title for entry in second.items], ["Frieren"])
        self.assertNotEqual(first.items[0].result_id, second.items[0].result_id)

    async def test_identical_concurrent_searches_are_single_flight(self):
        adapter = FakeAdapter("nyaa", [item("nyaa", "Frieren")], delay=0.03)
        service = self.service([adapter])

        first, second = await asyncio.gather(
            service.search("Frieren", 1, ("nyaa",)),
            service.search("Frieren", 1, ("nyaa",)),
        )

        self.assertEqual(adapter.calls, 1)
        self.assertNotEqual(first.items[0].result_id, second.items[0].result_id)

    async def test_close_failure_is_shared_with_waiters_and_can_be_retried(self):
        service = self.service([FakeAdapter("nyaa")])
        task = asyncio.current_task()
        assert task is not None
        service._inflight[(asyncio.get_running_loop(), ("test-close",))] = task
        first_wait_started = threading.Event()
        release_first_wait = threading.Event()
        wait_calls = 0
        wait_calls_lock = threading.Lock()

        def fail_to_drain(_timeout):
            nonlocal wait_calls
            with wait_calls_lock:
                wait_calls += 1
                call_number = wait_calls
            if call_number == 1:
                first_wait_started.set()
                release_first_wait.wait(1.0)
            return False

        with (
            patch.object(service, "_wait_for_inflight", side_effect=fail_to_drain),
            patch.object(service, "_cancel_inflight") as cancel_inflight,
            patch.object(service.registry, "aclose", new=AsyncMock()) as close_registry,
        ):
            owner = asyncio.create_task(service.aclose())
            self.assertTrue(await asyncio.to_thread(first_wait_started.wait, 1.0))
            waiter = asyncio.create_task(service.aclose())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            release_first_wait.set()
            results = await asyncio.gather(owner, waiter, return_exceptions=True)

        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(result, RuntimeError) for result in results))
        self.assertTrue(
            all("索引器仍有任务未退出" in str(result) for result in results)
        )
        cancel_inflight.assert_called_once_with()
        close_registry.assert_not_awaited()
        self.assertTrue(service._closing)
        self.assertFalse(service._closed)
        with self.assertRaises(IndexerUnavailable):
            await service.search("another", 1, ("nyaa",))

        with (
            patch.object(service, "_wait_for_inflight", return_value=True),
            patch.object(service.registry, "aclose", new=AsyncMock()) as close_registry,
        ):
            await service.aclose()

        close_registry.assert_awaited_once_with()
        self.assertFalse(service._closing)
        self.assertTrue(service._closed)

    async def test_idle_close_does_not_require_thread_pool(self):
        service = self.service([FakeAdapter("nyaa")])
        with (
            patch(
                "app.indexers.service.asyncio.to_thread",
                side_effect=RuntimeError("thread pool unavailable"),
            ),
            patch.object(service.registry, "aclose", new=AsyncMock()) as close_registry,
        ):
            await service.aclose()

        close_registry.assert_awaited_once_with()
        self.assertTrue(service._closed)

    async def test_close_cancels_inflight_search_before_registry_close(self):
        adapter = ShutdownAwareAdapter("nyaa", [item("nyaa", "Frieren")])
        registry = ShutdownAwareRegistry(adapter, finished=adapter.search_finished)
        service = IndexerService(
            registry=registry,
            result_store=self.store,
            clock=lambda: self.now,
            cache_ttl_seconds=30,
            site_timeout_seconds=1.0,
            total_timeout_seconds=1.5,
            max_results_per_site=2,
            max_concurrency=2,
        )
        search_task = asyncio.create_task(service.search("Frieren", 1, ("nyaa",)))
        await adapter.search_started.wait()

        close_task = asyncio.create_task(service.aclose())
        await asyncio.sleep(0)
        with self.assertRaises(IndexerUnavailable):
            await service.search("another", 1, ("nyaa",))
        await close_task

        with self.assertRaises(asyncio.CancelledError):
            await search_task
        self.assertTrue(registry.closed)
        self.assertTrue(registry.closed_after_operation)

    async def test_close_cancels_inflight_resolve_before_registry_close(self):
        adapter = ShutdownAwareAdapter("nyaa", [item("nyaa", "Frieren")])
        registry = ShutdownAwareRegistry(adapter, finished=adapter.resolve_finished)
        service = IndexerService(
            registry=registry,
            result_store=self.store,
            clock=lambda: self.now,
            cache_ttl_seconds=30,
            site_timeout_seconds=1.0,
            total_timeout_seconds=1.5,
            max_results_per_site=2,
            max_concurrency=2,
        )
        result_id = self.store.put(
            item("nyaa", "Frieren", magnet=f"magnet:?xt=urn:btih:{HASH}")
        )
        resolve_task = asyncio.create_task(service.resolve(result_id))
        await adapter.resolve_started.wait()

        await service.aclose()

        with self.assertRaises(asyncio.CancelledError):
            await resolve_task
        self.assertTrue(registry.closed)
        self.assertTrue(registry.closed_after_operation)


class CallerDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_mikan_caller_timeout_keeps_first_query_and_marks_site_partial(self):
        first = item("mikan", "Demo S01E01", magnet=f"magnet:?xt=urn:btih:{HASH}")
        request = IndexerMediaSearchRequest.create(title="Demo", season=1, episode=2)
        cancelled = asyncio.Event()
        adapter = FakeAdapter("mikan")
        service = IndexerService(
            registry=IndexerRegistry({"mikan": adapter}), result_store=IndexerResultStore(),
            site_timeout_seconds=2, total_timeout_seconds=3,
        )

        async def search(query):
            if query.query == "Demo 02":
                return IndexerPage([first], 1, False, False)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        try:
            with patch.object(adapter, "search", side_effect=search) as provider:
                result = await service.search_media(request, timeout_seconds=0.15)
                self.assertEqual([call.args[0].query for call in provider.call_args_list], ["Demo 02", "Demo"])
                self.assertTrue(cancelled.is_set())
                self.assertEqual([entry.title for entry in result.items], [first.title])
                self.assertTrue(result.partial)
                self.assertFalse(result.complete or result.cached)
                self.assertEqual([(error.site_id, error.code) for error in result.errors], [("mikan", "timeout")])
                statuses = search_payload(service, result)["site_statuses"]
                self.assertEqual([(row["site_id"], row["status"]) for row in statuses], [("mikan", "partial")])
            adapter.items = [item("mikan", "Demo S01E02", magnet=f"magnet:?xt=urn:btih:{HASH}")]
            fresh = await service.search_media(request)
            self.assertFalse(fresh.cached)
            self.assertEqual([entry.title for entry in fresh.items], ["Demo S01E02"])
            self.assertFalse(fresh.partial)
        finally:
            await service.aclose()

    async def test_retry_during_cancel_cleanup_does_not_join_cancelled_search(self):
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class SlowCleanupAdapter(FakeAdapter):
            async def search(self, request):
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cleaning.set()
                        await release.wait()
                        raise
                return IndexerPage([], request.page, False, True)

        adapter = SlowCleanupAdapter("nyaa")
        service = IndexerService(registry=IndexerRegistry({"nyaa": adapter}),
                                 result_store=IndexerResultStore())
        request = IndexerMediaSearchRequest.create(title="Example")
        first = asyncio.create_task(service.search_media(request))
        retried = None
        try:
            await asyncio.wait_for(entered.wait(), 1)
            first.cancel()
            await asyncio.wait_for(cleaning.wait(), 1)
            started = asyncio.get_running_loop().time()
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(service.search_media(request, timeout_seconds=0.02), 1)
            self.assertLess(asyncio.get_running_loop().time() - started, 0.5)
            self.assertFalse(first.done(), "短请求超时不能强制打断旧任务清理")
            retried = asyncio.create_task(service.search_media(request))
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            result = await retried
            self.assertEqual(result.sites_succeeded, ("nyaa",))
            self.assertTrue(result.complete)
            self.assertFalse(result.cached)
            self.assertEqual(adapter.calls, 2)
        finally:
            release.set()
            await asyncio.gather(first, *([retried] if retried is not None else []), return_exceptions=True)
            await service.aclose()

    async def test_short_waiter_keeps_ready_results_without_stopping_long_waiter(self):
        fast = FakeAdapter("fast", [IndexerItem("fast", "Fast", "Example 1080p", magnet="magnet:?xt=urn:btih:" + HASH, download_state="ready", download_kinds=("magnet",))])
        slow = FakeAdapter("slow", [IndexerItem("slow", "Slow", "Example 2160p", magnet="magnet:?xt=urn:btih:" + "b" * 40, download_state="ready", download_kinds=("magnet",))], delay=0.15)
        service = IndexerService(registry=IndexerRegistry(cast(dict[str, IndexerAdapter], {"fast": fast, "slow": slow})), result_store=IndexerResultStore())
        request = IndexerMediaSearchRequest.create(title="Example")
        try:
            short, full = await asyncio.gather(
                service.search_media(request, timeout_seconds=0.05),
                service.search_media(request, timeout_seconds=1),
            )
            self.assertEqual(len(short.items), 1)
            self.assertEqual(short.sites_succeeded, ("fast",))
            self.assertTrue(short.partial)
            self.assertFalse(short.complete)
            self.assertFalse(short.cached)
            self.assertEqual([(e.site_id, e.code) for e in short.errors], [("slow", "timeout")])
            self.assertEqual(len(full.items), 2)
            self.assertTrue(full.complete)
            self.assertFalse(full.partial)
            self.assertEqual((fast.calls, slow.calls), (1, 1))
            cached = await service.search_media(request)
            self.assertEqual(len(cached.items), 2)
            self.assertTrue(cached.complete)
        finally:
            await service.aclose()

    async def test_deadline_without_results_cancels_last_waiter_and_does_not_cache_empty(self):
        tracker = {"active": 0, "maximum": 0}
        slow = FakeAdapter("slow", delay=1, tracker=tracker)
        service = IndexerService(registry=IndexerRegistry(cast(dict[str, IndexerAdapter], {"slow": slow})), result_store=IndexerResultStore())
        request = IndexerMediaSearchRequest.create(title="Example")
        try:
            with self.assertRaises(TimeoutError):
                await service.search_media(request, timeout_seconds=0.02)
            self.assertEqual(tracker["active"], 0)
            slow.delay = 0
            result = await service.search_media(request)
            self.assertTrue(result.complete)
            self.assertFalse(result.cached)
            self.assertEqual(slow.calls, 2)
        finally:
            await service.aclose()


if __name__ == "__main__":
    unittest.main()


class PublicSiteSelectionTests(unittest.TestCase):
    def test_public_selection_preserves_scope_and_error_contract(self):
        registry = IndexerRegistry({"nyaa": FakeAdapter("nyaa"), "sukebei": FakeAdapter("sukebei")})
        service = IndexerService(registry=registry, result_store=IndexerResultStore(),
                                 enabled_site_ids=("nyaa",), sukebei_authorized=False)
        with patch.dict(os.environ, {"INDEXER_SEARCH_ENABLED": "0"}):
            for scope in ("manual", "agent"):
                with self.subTest(scope=scope):
                    self.assertEqual(service.select_sites(["NYAA", "nyaa"], scope=scope), ("nyaa",))
                    for requested in (["sukebei"], ["unknown"], []):
                        with self.subTest(requested=requested), self.assertRaises(IndexerValidationError) as caught:
                            service.select_sites(requested, scope=scope)
                        self.assertEqual(caught.exception.code, "validation_error")
                        self.assertEqual(caught.exception.public_message,
                                         "未选择可用资源站点，请在设置中重新选择" if not requested else "搜索参数无效")
