"""媒体订阅数据一致性、检查失效与安全下载准入测试。"""
from __future__ import annotations

from tests.support import seed_media_subscription_candidates

import asyncio
import os
import threading
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app import database as db
from app.indexers.models import AggregatedIndexerResult, IndexerItem
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.modules.media_subscriptions import (
    MediaSubscriptionError,
    MediaSubscriptionService,
    _ExpectedMedia,
    _rotated_missing_targets,
    _tmdb_detail,
)
from tests.support import IsolatedDatabaseTestCase


async def check_resource_candidates(service, row, detail, targets):
    """给真实检查编排提供库存事实，检索、发布、取消与终结仍执行生产链。"""
    result: dict[str, Any] = {"status": "missing", "candidate_count": 0, "auto_submitted": 0, "missing": []}
    tv = row["media_type"] == "tv"
    if tv:
        result["_search_rotation"] = None
    with patch.object(
        service, "_check_tv" if tv else "_check_movie",
        new=AsyncMock(return_value=(result, detail, targets)),
    ), patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications", return_value=0):
        return (await service.check_subscription(int(row["id"])))["result"]


class MediaSubscriptionTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_download_admissions")
            conn.execute("DELETE FROM media_subscription_candidates")
            conn.execute("DELETE FROM media_subscription_runs")
            conn.execute("DELETE FROM media_subscriptions")

    def test_search_failures_are_correlated_without_changing_inventory_missing_results(self):
        import json

        from app.indexers.models import AggregatedIndexerResult, IndexerProviderError

        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        expected = [_ExpectedMedia("tmdb:86034:tv:S01E001", season=1, episode=1)]
        error = IndexerProviderError("failed-site", "timeout", "https://secret.invalid/?token=sensitive-value")
        cases = (
            ("empty", ("site",), [], False),
            ("unavailable", (), [error], True),
            ("partial", ("site",), [error], True),
        )
        results = []
        async def run(awaitable):
            return await awaitable
        for outcome, succeeded, errors, partial in cases:
            with self.subTest(outcome=outcome):
                response = AggregatedIndexerResult(query="private title", page=1, items=[], sites_attempted=("site", "failed-site"), sites_succeeded=succeeded, errors=errors, partial=partial)
                indexer = SimpleNamespace(media_site_route=lambda **_: ["site", "failed-site"], search_media=AsyncMock(return_value=response))
                with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                    "app.modules.media_subscriptions._tmdb_detail", return_value={"name": "Fixture"}
                ), patch.object(service, "_expected_tv", new=AsyncMock(return_value=(expected, 0, set(), []))), patch(
                    "app.modules.media_subscriptions.inspect_series_episode_sources", return_value=[{"server_type": "jellyfin", "status": "ready", "episodes": []}]
                ), patch("app.modules.media_subscriptions.get_indexer_service", return_value=indexer), patch(
                    "app.modules.media_subscriptions.run_indexer_awaitable", new=run
                ), patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications", return_value=0), self.assertLogs(
                    "app.modules.media_subscriptions", level="INFO"
                ) as logs:
                    checked = asyncio.run(service.check_subscription(subscription_id))
                results.append(checked["result"])
                self.assertEqual(checked["result"]["status"], "missing")
                self.assertEqual(checked["result"]["candidate_count"], 0)
                events = [record for record in logs.records if hasattr(record, "media_subscription_search")]
                self.assertEqual(len(events), 1)
                event = getattr(events[0], "media_subscription_search")
                self.assertEqual((event["outcome"], event["subscription_id"], event["media_type"], event["season"], event["episode"]),
                                 (outcome, subscription_id, "tv", 1, 1))
                self.assertEqual(event["run_id"], media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["id"])
                self.assertEqual(event["source_errors"], [{"site_id": item.site_id, "code": item.code} for item in errors])
                self.assertEqual(json.loads(events[0].getMessage().split(" ", 1)[1]), event)
                self.assertNotIn("sensitive-value", " ".join(logs.output))
                self.assertNotIn("private title", " ".join(logs.output))
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_preview_search_items_distinguish_incomplete_and_empty_results(self):
        service = MediaSubscriptionService()
        tv = self._seed_subscription()
        movie = self._seed_subscription(tmdb_id="7", media_type="movie")
        source = {"server_type": "jellyfin", "status": "ready", "episodes": [], "present": False}
        episode = _ExpectedMedia("tmdb:86034:tv:S01E001", season=1, episode=1)
        for status, succeeded, partial in (("unavailable", (), True), ("partial", ("site",), True),
                                            ("empty", ("site",), False)):
            response = AggregatedIndexerResult(query="fixture", page=1, items=[], sites_attempted=("site",),
                                               sites_succeeded=succeeded, partial=partial)
            with (
                self.subTest(status=status),
                patch("app.modules.media_subscriptions._tmdb_detail", return_value={"release_date": "2000-01-01"}),
                patch.object(service, "_expected_tv", new=AsyncMock(return_value=([episode], 0, set(), []))),
                patch("app.modules.media_subscriptions.inspect_media_identity_sources", return_value=[source]),
                patch("app.modules.media_subscriptions.inspect_series_episode_sources", return_value=[source]),
                patch.object(service, "_search_resources", new=AsyncMock(return_value=response)),
                patch("app.modules.media_subscriptions._resolve_search_sites", return_value=["site"]),
            ):
                for sid in (tv, movie):
                    page = service.check_updates(subscription_id=sid)
                    item, = page["items"]
                    search = item["resource_search"]
                    result, = search["items"]
                    self.assertEqual((item["status"], search["status"], result["status"]),
                                     ("missing", "partial" if partial else "empty", status))

    def test_unavailable_movie_sites_do_not_imply_no_candidates(self):
        service = MediaSubscriptionService()
        sid = self._seed_subscription(tmdb_id="7", media_type="movie")
        with patch("app.modules.media_subscriptions._tmdb_detail", return_value={"title": "Movie", "release_date": "2000-01-01"}), patch(
            "app.modules.media_subscriptions.inspect_media_identity_sources",
            return_value=[{"server_type": "jellyfin", "status": "ready", "present": False}],
        ), patch("app.modules.media_subscriptions._resolve_search_sites", return_value=[]):
            page = service.check_updates(subscription_id=sid)
        self.assertEqual((page["status"], page["partial_search_count"]), ("partial", 1))
        item, = page["items"]
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["resource_search"]["status"], "unavailable")
        self.assertEqual(item["delivery"]["state"], "partial_unavailable")

    def test_movie_preview_and_live_share_facts_without_preview_writes(self):
        from datetime import date, timedelta
        from itertools import product

        from app.modules.media_identity import build_media_key

        service = MediaSubscriptionService()
        sid = self._seed_subscription(tmdb_id="7", media_type="movie")
        dates = ("", (date.today() - timedelta(days=1)).isoformat(),
                 (date.today() + timedelta(days=1)).isoformat())
        for release, complete, present, active in product(dates, (True, False), (True, False), (True, False)):
            with self.subTest(release=release, complete=complete, present=present, active=active):
                sources = [{"status": "ready", "present": present}]
                if not complete:
                    sources.append({"status": "unavailable", "present": False})
                admissions = [{"media_key": build_media_key("7", "movie")}] if active else []
                before = media_subscriptions_repo.get_media_subscription(sid)
                assert before is not None
                with (
                    patch("app.modules.media_subscriptions._tmdb_detail", return_value={"title": "Fixture", "release_date": release}),
                    patch("app.modules.media_subscriptions.inspect_media_identity_sources", return_value=sources),
                    patch.object(media_subscriptions_repo, "list_active_media_download_admissions", return_value=admissions),
                    patch.object(service, "_sync_admissions", new=AsyncMock()) as sync,
                    patch.object(service, "_preview_search_movie", new=AsyncMock(return_value=service._empty_preview_search("empty"))),
                    patch.object(service, "_search_resources", new=AsyncMock(return_value=None)) as search,
                    patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications", return_value=0),
                ):
                    preview = asyncio.run(service.preview_subscription_updates(sid))
                    after = media_subscriptions_repo.get_media_subscription(sid)
                    assert after is not None
                    self.assertEqual(dict(before), dict(after))
                    sync.assert_not_awaited()
                    search.assert_not_awaited()
                    live = asyncio.run(service.check_subscription(sid))["result"]
                for field in ("status", "expected_count", "local_count", "missing_count", "inflight_count",
                              "future_count", "unknown_air_date_count", "inventory_complete"):
                    self.assertEqual(preview[field], live[field], field)
                self.assertEqual(live["future_count"], int(release == dates[2]))
                self.assertEqual(live["unknown_air_date_count"], int(not release))
                self.assertEqual(live["missing_count"], int(complete and release == dates[1] and not present and not active))

    def test_search_cancellation_keeps_preview_and_live_exception_contracts(self):
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription(tmdb_id="7", media_type="movie")
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        async def run(awaitable):
            return await awaitable
        for preview in (True, False):
            for failure in (RuntimeError("sensitive-value"), MediaSubscriptionError("cancel", code="cancelled"),
                            MediaSubscriptionError("reject", code="invalid"), asyncio.CancelledError("cancel")):
                with self.subTest(preview=preview, failure=type(failure).__name__, code=getattr(failure, "code", "")):
                    indexer = SimpleNamespace(media_site_route=lambda **_: ["site"], search_media=AsyncMock(side_effect=failure))
                    with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                        "app.modules.media_subscriptions.get_indexer_service", return_value=indexer
                    ), patch("app.modules.media_subscriptions.run_indexer_awaitable", new=run), self.assertLogs(
                        "app.modules.media_subscriptions", level="INFO"
                    ) as logs:
                        coroutine = (service._preview_search_movie(row, {}, limit_per_media=3) if preview
                                     else check_resource_candidates(service, row, {}, [_ExpectedMedia("tmdb:7:movie")]))
                        propagated = isinstance(failure, asyncio.CancelledError) or (not preview and isinstance(failure, MediaSubscriptionError))
                        if propagated:
                            with self.assertRaises(type(failure)) as caught:
                                asyncio.run(coroutine)
                            self.assertIs(caught.exception, failure)
                        else:
                            result = asyncio.run(coroutine)
                            if preview:
                                assert isinstance(result, dict)
                                self.assertEqual(result["status"], "unavailable")
                            else:
                                self.assertEqual((result["candidate_count"], result["auto_submitted"]), (0, 0))
                    event = next(record.media_subscription_search for record in logs.records if hasattr(record, "media_subscription_search"))
                    expected = ("cancelled" if isinstance(failure, asyncio.CancelledError) or (not preview and getattr(failure, "code", "") == "cancelled")
                                else "rejected" if propagated else "unavailable")
                    self.assertEqual(event["outcome"], expected)
                    self.assertEqual(event["error_type"], type(failure).__name__)
                    self.assertEqual(event["failure_stage"], "search")
                    self.assertNotIn("sensitive-value", " ".join(logs.output))

    def test_four_search_paths_keep_requests_when_page_search_is_hidden(self):
        from app.indexers.models import (
            AggregatedIndexerResult,
            IndexerItem,
            IndexerMediaSearchRequest,
        )
        from app.indexers.ranking import rank_item

        service = MediaSubscriptionService()
        detail = {"original_name": "TV original", "original_title": "Movie original"}
        observed = {}
        async def run(awaitable):
            return await awaitable
        for media_type in ("tv", "movie"):
            subscription_id = self._seed_subscription(tmdb_id="7", media_type=media_type)
            row = media_subscriptions_repo.get_media_subscription(subscription_id)
            target = _ExpectedMedia("tmdb:7:tv:S01E002", season=1, episode=2)
            for preview in (True, False):
                response = AggregatedIndexerResult(query="fixture", page=1, items=[], sites_attempted=("site",), sites_succeeded=("site",))
                async def search(request, sites):
                    if request.media_type == "tv":
                        response.items = [rank_item(IndexerItem("site", "Site", "TV original 2020 S01E02 1080p",
                                                              result_id="later-season-resource-001", download_state="ready",
                                                              download_kinds=("magnet",)),
                                                    media=request, fallback_query=request.title)]
                    return response
                indexer = SimpleNamespace(media_site_route=lambda **_: ["site"], search_media=AsyncMock(side_effect=search))
                with patch.dict(os.environ, {"INDEXER_SEARCH_ENABLED": "0"}), patch(
                    "app.modules.media_subscriptions.get_indexer_service", return_value=indexer
                ), patch("app.modules.media_subscriptions.run_indexer_awaitable", new=run):
                    if media_type == "tv":
                        coroutine = (service._preview_search_missing_tv(row, detail, [target], max_search_episodes=3, limit_per_media=3)
                                     if preview else check_resource_candidates(service, row, detail, [target]))
                    else:
                        coroutine = (service._preview_search_movie(row, detail, limit_per_media=3)
                                     if preview else check_resource_candidates(service, row, detail, [_ExpectedMedia("tmdb:7:movie")]))
                    result = asyncio.run(coroutine)
                if media_type == "tv":
                    self.assertEqual(result["candidate_count"], 1)
                request, sites = indexer.search_media.call_args.args
                assert row is not None
                original = detail["original_name" if media_type == "tv" else "original_title"]
                options: dict = ({"aliases": [row["title"], original], "sort_mode": "published_desc", "season": 1, "episode": 2}
                           if media_type == "tv" else {})
                assert row is not None
                expected = IndexerMediaSearchRequest.create(title=row["title"], original_title=original, year=row["year"], media_type=media_type, **options)
                self.assertEqual(request, expected)
                self.assertEqual(sites, ["site"])
                observed[(media_type, preview)] = request
            self.assertEqual(observed[(media_type, True)], observed[(media_type, False)])

    @staticmethod
    def _seed_subscription(*, tmdb_id: str = "86034", media_type: str = "tv") -> int:
        return media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id=tmdb_id,
            tmdb_id=tmdb_id,
            media_type=media_type,
            title="平凡职业造就世界最强" if media_type == "tv" else "沙丘",
            year="2019" if media_type == "tv" else "2021",
            monitor_mode="missing",
            action="confirm",
            download_target="guangya",
            check_interval_minutes=60,
        )

    @staticmethod
    def _add_candidates(
        subscription_id: int, *, media_key: str, result_ids: tuple[str, ...], expires_at: str = "2099-01-01 00:00:00",
    ) -> list[int]:
        return seed_media_subscription_candidates(
            subscription_id,
            media_key,
            season=1,
            episode=1,
            candidates=[
                {
                    "result_id": result_id,
                    "site_id": "mikan",
                    "site_name": "Mikan",
                    "title": f"资源 {result_id}",
                    "size_text": "1.2 GB",
                    "size_bytes": 1_288_490_188,
                    "seeders": 12,
                    "published_at": "2026-08-09 10:00:00",
                    "relevance_score": 98,
                    "download_state": "available",
                    "match_reasons": ["精确季集"],
                }
                for result_id in result_ids
            ],
            expires_at=expires_at,
        )

    def test_candidate_list_filters_history_before_its_limit(self):
        subscription_id = self._seed_subscription()
        key = "tmdb:86034:tv:S01E001"
        historical = self._add_candidates(subscription_id, media_key=key,
            result_ids=tuple(f"history-{i}" for i in range(500)), expires_at="2000-01-01 00:00:00")
        current = seed_media_subscription_candidates(
            subscription_id, key, season=1, episode=1,
            candidates=[{"result_id": value, "site_id": "mikan", "title": value,
                         "relevance_score": 90, "download_state": "ready"}
                        for value in ("current-available", "current-submitted", "current-dismissed")],
            expires_at="2099-01-01 00:00:00",
        )
        request_id, _ = download_requests_repo.create_download_request("candidate-list-followup", "magnet")
        download_requests_repo.update_download_request(request_id, status="downloading", targets="guangya", gy_status="downloading")
        media_subscriptions_repo.update_media_subscription_candidate(current[1], status="submitted", request_id=request_id)
        media_subscriptions_repo.update_media_subscription_candidate(current[2], status="dismissed")
        service = MediaSubscriptionService()
        with patch("app.repositories.media_subscriptions.get_conn", wraps=db.get_conn) as connect:
            rows = service.list_candidates(subscription_id)
        # 一次读取订阅，一次维护到期状态并读取候选；不能恢复为逐条/多连接查找。
        self.assertEqual(connect.call_count, 2)
        self.assertEqual({row["id"] for row in rows}, set(current[:2]))
        submitted = next(row for row in rows if row["status"] == "submitted")
        self.assertEqual(submitted["delivery"]["request_status"], "downloading")
        get_media_subscription_candidate_result = media_subscriptions_repo.get_media_subscription_candidate(historical[0])
        assert get_media_subscription_candidate_result is not None
        self.assertEqual(get_media_subscription_candidate_result["status"], "expired")
        self.assertEqual(service.get_subscription(subscription_id)["candidate_count"], len(rows))
        self.assertEqual([row["id"] for row in media_subscriptions_repo.list_media_subscription_candidates(subscription_id)], current[:1])
        history = media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=(), limit=500)
        self.assertEqual(len(history), 500)
        self.assertTrue(all(row["status"] == "expired" for row in history))
        limited = media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=("available", "submitted"), limit=1)
        self.assertEqual(len(limited), 1)
        media_subscriptions_repo.update_media_subscription_candidate(current[0], expires_at="2000-01-01 00:00:00")
        self.assertEqual([row["id"] for row in service.list_candidates(subscription_id)], current[1:2])
        get_media_subscription_candidate_result_2 = media_subscriptions_repo.get_media_subscription_candidate(current[0])
        assert get_media_subscription_candidate_result_2 is not None
        self.assertEqual(get_media_subscription_candidate_result_2["status"], "expired")

    def test_create_normalizes_identity_and_atomically_upserts_same_tmdb_media(self) -> None:
        service = MediaSubscriptionService()
        detail = {
            "name": "平凡职业造就世界最强",
            "original_name": "ありふれた職業で世界最強",
            "first_air_date": "2019-07-08",
            "poster_path": "/poster.jpg",
        }
        with patch("app.modules.media_subscriptions.TMDBClient.detail", return_value=detail):
            first = asyncio.run(service.create_subscription({
                "provider": "tmdb",
                "external_id": "00086034",
                "tmdb_id": "00086034",
                "media_type": "tv",
                "monitor_mode": "selected",
                "seasons": [2, "1", 2],
                "sites": ["Mikan", "mikan", "ani"],
                "action": "confirm",
            }))
            second = asyncio.run(service.create_subscription({
                "tmdb_id": "86034",
                "media_type": "tv",
                "monitor_mode": "selected",
                "seasons": [3],
                "sites": ["mikan"],
                "action": "notify",
            }))

        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["subscription"]["id"], second["subscription"]["id"])
        self.assertEqual(second["subscription"]["tmdb_id"], "86034")
        self.assertEqual(second["subscription"]["seasons"], [3])
        self.assertEqual(second["subscription"]["sites"], ["mikan"])
        self.assertEqual(second["subscription"]["action"], "notify")
        self.assertEqual(int(second["subscription"]["check_interval_minutes"]), 4320)
        self.assertEqual(int(second["subscription"]["revision"]), 2)
        self.assertEqual(media_subscriptions_repo.count_media_subscriptions(), 1)

    def test_repository_and_agent_creation_share_subscription_defaults(self) -> None:
        from app.modules.media_subscriptions import subscription_create_arguments

        defaults = media_subscriptions_repo.MEDIA_SUBSCRIPTION_DEFAULTS
        arguments = subscription_create_arguments({
            "provider": "tmdb", "external_id": "43", "media_type": "tv",
        })
        for key in ("check_interval_minutes", "action", "download_target", "enabled"):
            self.assertEqual(arguments[key], defaults[key])
        for create, identity in (
            (media_subscriptions_repo.add_media_subscription, "43"),
            (media_subscriptions_repo.upsert_media_subscription, "44"),
        ):
            with self.subTest(create=create.__name__):
                result = create(
                    provider="tmdb", external_id=identity, tmdb_id=identity,
                    media_type="tv", title="默认配置",
                )
                identifier = result[0] if isinstance(result, tuple) else result
                row = media_subscriptions_repo.get_media_subscription(identifier)
                self.assertIsNotNone(row)
                assert row is not None
                for key in ("monitor_mode", "action", "download_target", "check_interval_minutes"):
                    self.assertEqual(row[key], defaults[key])
                self.assertEqual(bool(row["enabled"]), defaults["enabled"])
                self.assertEqual(bool(row["include_specials"]), defaults["include_specials"])

    def test_movie_and_update_validation_reject_unsafe_or_unknown_fields(self) -> None:
        service = MediaSubscriptionService()
        detail = {
            "title": "沙丘",
            "original_title": "Dune",
            "release_date": "2021-09-15",
            "poster_path": "/dune.jpg",
        }
        with patch("app.modules.media_subscriptions.TMDBClient.detail", return_value=detail):
            with self.assertRaisesRegex(MediaSubscriptionError, "电影订阅不支持"):
                asyncio.run(service.create_subscription({
                    "tmdb_id": "438631",
                    "media_type": "movie",
                    "monitor_mode": "selected",
                    "seasons": [1],
                }))
        subscription_id = self._seed_subscription()
        with self.assertRaisesRegex(MediaSubscriptionError, "不支持的订阅参数"):
            service.update_subscription(subscription_id, {"title": "越权修改"})

    def test_stats_are_aggregated_without_loading_subscription_details(self) -> None:
        active_id = self._seed_subscription(tmdb_id="100")
        disabled_id = self._seed_subscription(tmdb_id="101")
        inconclusive_id = self._seed_subscription(tmdb_id="102")
        media_subscriptions_repo.update_media_subscription_config(active_id, status="missing")
        media_subscriptions_repo.update_media_subscription_config(disabled_id, enabled=0, status="missing")
        media_subscriptions_repo.update_media_subscription_config(inconclusive_id, status="inconclusive")
        seed_media_subscription_candidates(
            active_id,
            "tmdb:100:tv:S01E001",
            season=1,
            episode=1,
            candidates=[{
                "result_id": "available-result",
                "site_id": "mikan",
                "site_name": "Mikan",
                "title": "可用资源",
                "download_state": "available",
            }],
            expires_at="2099-01-01 00:00:00",
        )
        # 候选夹具通过真实 claim/cancel 后回到 new；这里准备聚合所需的历史巡检状态。
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET status='missing' WHERE id=?", (active_id,))

        with patch(
            "app.repositories.media_subscriptions.list_media_subscriptions",
            side_effect=AssertionError("stats must not load all rows"),
        ):
            stats = MediaSubscriptionService().stats()

        self.assertEqual(stats, {
            "media_total": 3,
            "media_active": 2,
            "media_missing": 2,
            "media_inconclusive": 1,
            "candidate_total": 1,
        })

    def test_stats_ignore_residual_candidates_from_soft_deleted_subscriptions(self) -> None:
        subscription_id = self._seed_subscription(tmdb_id="deleted")
        seed_media_subscription_candidates(
            subscription_id,
            "tmdb:deleted:tv:S01E001",
            season=1,
            episode=1,
            candidates=[{
                "result_id": "stale-result",
                "site_id": "mikan",
                "site_name": "Mikan",
                "title": "历史残留资源",
                "download_state": "available",
            }],
            expires_at="2099-01-01 00:00:00",
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET deleted_at=? WHERE id=?",
                (db.now(), subscription_id),
            )

        stats = MediaSubscriptionService().stats()

        self.assertEqual(stats["media_total"], 0)
        self.assertEqual(stats["candidate_total"], 0)

    def test_scope_changes_validate_merged_state_inside_the_write_transaction(self) -> None:
        import json

        service = MediaSubscriptionService()
        sid = self._seed_subscription()
        service.update_subscription(sid, {"seasons": [1]})
        barrier = threading.Barrier(2)
        original = media_subscriptions_repo.update_media_subscription_config
        successes, failures = [], []

        def synchronized_update(*args, **kwargs):
            barrier.wait(timeout=5)
            return original(*args, **kwargs)

        def edit(fields):
            try:
                successes.append(service.update_subscription(sid, fields))
            except Exception as exc:
                failures.append(exc)

        with patch.object(media_subscriptions_repo, "update_media_subscription_config", side_effect=synchronized_update):
            threads = [threading.Thread(target=edit, args=(fields,)) for fields in (
                {"monitor_mode": "selected"}, {"seasons": []},
            )]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
                self.assertFalse(thread.is_alive())
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], MediaSubscriptionError)
        row = media_subscriptions_repo.get_media_subscription(sid)
        assert row is not None
        self.assertFalse(row["monitor_mode"] == "selected" and not json.loads(row["seasons_json"]))

    def test_invalid_seasons_are_rejected_before_any_configuration_change(self) -> None:
        service = MediaSubscriptionService()
        sid = self._seed_subscription()
        for value in (1.9, -0.1, True, "1.9", 101, float("nan")):
            with self.subTest(value=value):
                before_row = media_subscriptions_repo.get_media_subscription(sid)
                assert before_row is not None
                before = dict(before_row)
                with self.assertRaises(MediaSubscriptionError):
                    service.update_subscription(sid, {"monitor_mode": "selected", "seasons": [value]})
                after_row = media_subscriptions_repo.get_media_subscription(sid)
                assert after_row is not None
                self.assertEqual(dict(after_row), before)
                with self.assertRaises(MediaSubscriptionError):
                    asyncio.run(service.create_subscription({"tmdb_id": "9", "seasons": [value]}))
        saved = service.update_subscription(sid, {"monitor_mode": "selected", "seasons": ["2", 0, 1, "2"]})
        self.assertEqual(saved["seasons"], [0, 1, 2])

    def test_interval_writes_share_domain_range_and_preserve_legacy_values(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()

        unchanged = service.update_subscription(subscription_id, {"action": "notify"})
        self.assertEqual(int(unchanged["check_interval_minutes"]), 60)

        for interval in (5, 60, 1440, 4320, 4321, 10080):
            updated = service.update_subscription(
                subscription_id, {"check_interval_minutes": interval}
            )
            self.assertEqual(int(updated["check_interval_minutes"]), interval)

        for interval in (0, 4, 10081):
            with self.subTest(interval=interval):
                with self.assertRaisesRegex(MediaSubscriptionError, "检查间隔必须在 5 到 10080 分钟之间"):
                    service.update_subscription(
                        subscription_id, {"check_interval_minutes": interval}
                    )
        with self.assertRaisesRegex(MediaSubscriptionError, "检查间隔必须是整数"):
            service.update_subscription(
                subscription_id, {"check_interval_minutes": "hourly"}
            )

    def test_non_tmdb_identity_requires_confirmed_mapping(self) -> None:
        service = MediaSubscriptionService()
        with patch("app.modules.media_subscriptions.TMDBClient.detail") as detail:
            with self.assertRaises(MediaSubscriptionError) as ctx:
                asyncio.run(service.create_subscription({
                    "provider": "bangumi",
                    "external_id": "12345",
                    "tmdb_id": "86034",
                    "media_type": "tv",
                }))
        self.assertEqual(ctx.exception.code, "mapping_required")
        detail.assert_not_called()

    def test_config_update_invalidates_old_run_candidates_and_download_intent(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        media_key = "tmdb:86034:tv:S01E001"
        candidate_id = self._add_candidates(
            subscription_id, media_key=media_key, result_ids=("result-a",)
        )[0]
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "manual")
        assert (run_id) is not None
        get_media_subscription_result = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result is not None
        revision = int(get_media_subscription_result["revision"])
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key=media_key,
            tmdb_id="86034",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=revision,
            require_active_check=True,
        )
        assert isinstance(admission_id, int)
        self.assertGreater(admission_id or 0, 0)

        updated = service.update_subscription(subscription_id, {"action": "notify"})
        self.assertEqual(updated["status"], "new")
        self.assertEqual(int(updated["revision"]), revision + 1)
        get_media_subscription_candidate_result_3 = media_subscriptions_repo.get_media_subscription_candidate(candidate_id)
        assert get_media_subscription_candidate_result_3 is not None
        self.assertEqual(get_media_subscription_candidate_result_3["status"], "expired")
        with db.get_conn() as conn:
            admission = conn.execute(
                "SELECT status FROM media_download_admissions WHERE id=?", (admission_id,)
            ).fetchone()
            run = conn.execute(
                "SELECT status FROM media_subscription_runs WHERE id=?", (run_id,)
            ).fetchone()
        self.assertEqual(admission["status"], "cancelled")
        self.assertEqual(run["status"], "cancelled")
        committed = media_subscriptions_repo.finalize_media_subscription_check(
            subscription_id,
            run_id,
            status="satisfied",
            run_status="satisfied",
            summary="旧检查结果",
            payload={"status": "satisfied"},
            interval_minutes=60,
            expected_count=1,
            local_count=1,
            missing_count=0,
            missing_json="[]",
            result_json='{"status":"satisfied"}',
            subscription_revision=revision,
        )
        self.assertFalse(committed)
        get_media_subscription_result_2 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_2 is not None
        self.assertEqual(get_media_subscription_result_2["status"], "new")

    def test_queued_scheduler_yields_to_a_completed_manual_check(self):
        from app.modules.media_subscription_scheduler import MediaSubscriptionScheduler

        service = MediaSubscriptionService()
        sid = self._seed_subscription(media_type="movie")
        due, = media_subscriptions_repo.list_due_media_subscriptions()
        self.assertEqual(due["id"], sid)
        facts = {"status": "satisfied", "expected_count": 1, "local_count": 1, "missing_count": 0}
        with patch.object(service, "_check_movie", new=AsyncMock(return_value=(facts, {}, []))) as inspect, patch(
            "app.modules.media_subscription_scheduler.get_media_subscription_service", return_value=service,
        ), patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications"):
            asyncio.run(service.check_subscription(sid))
            self.assertFalse(media_subscriptions_repo.list_due_media_subscriptions())
            # 周期线程在列表读取后才被调度，此时手动检查已推进下次运行时间。
            MediaSubscriptionScheduler()._execute(due["id"])
            self.assertEqual(inspect.await_count, 1)
            asyncio.run(service.check_subscription(sid))
            with db.get_conn() as conn:
                conn.execute("UPDATE media_subscriptions SET next_check_at='2000-01-01 00:00:00' WHERE id=?", (sid,))
            MediaSubscriptionScheduler()._execute(sid)
            self.assertEqual(inspect.await_count, 3)
        history = media_subscriptions_repo.list_media_subscription_runs(subscription_id=sid)
        self.assertCountEqual([row["trigger_type"] for row in history], ["manual", "manual", "scheduler"])

    def test_stale_run_cannot_overwrite_or_dispatch_after_reclaim(self) -> None:
        subscription_id = self._seed_subscription()
        media_key = "tmdb:86034:tv:S01E001"
        candidate_id = self._add_candidates(
            subscription_id, media_key=media_key, result_ids=("stale-run",)
        )[0]
        stale_run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "scheduler")
        assert (stale_run_id) is not None
        get_media_subscription_result_3 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_3 is not None
        revision = int(get_media_subscription_result_3["revision"])
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET updated_at=datetime('now','localtime','-31 minutes') "
                "WHERE id=?",
                (subscription_id,),
            )

        self.assertEqual(media_subscriptions_repo.recover_stale_media_subscription_checks(stale_minutes=30), 1)
        current_run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "retry")
        assert (current_run_id) is not None
        self.assertNotEqual(stale_run_id, current_run_id)
        self.assertFalse(media_subscriptions_repo.media_subscription_check_is_active(
            subscription_id, revision, run_id=stale_run_id
        ))
        self.assertTrue(media_subscriptions_repo.media_subscription_check_is_active(
            subscription_id, revision, run_id=current_run_id
        ))

        stale_admission = media_subscriptions_repo.claim_media_download_admission(
            media_key=media_key,
            tmdb_id="86034",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=revision,
            require_active_check=True,
            check_run_id=stale_run_id,
        )
        self.assertEqual(stale_admission, 0)

        stale_committed = media_subscriptions_repo.finalize_media_subscription_check(
            subscription_id,
            stale_run_id,
            status="satisfied",
            run_status="satisfied",
            summary="迟到的旧检查结果",
            payload={"status": "satisfied"},
            interval_minutes=60,
            expected_count=1,
            local_count=1,
            missing_count=0,
            missing_json="[]",
            result_json='{"status":"satisfied","run":"stale"}',
            subscription_revision=revision,
            confirmed_library_keys=(media_key,),
        )
        self.assertFalse(stale_committed)
        candidate = media_subscriptions_repo.get_media_subscription_candidate(candidate_id, refresh_expiry=False)
        assert candidate is not None
        self.assertEqual(candidate["status"], "available")
        get_media_subscription_result_4 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_4 is not None
        self.assertEqual(get_media_subscription_result_4["status"], "checking")

        current_committed = media_subscriptions_repo.finalize_media_subscription_check(
            subscription_id,
            current_run_id,
            status="missing",
            run_status="missing",
            summary="当前检查结果",
            payload={"status": "missing"},
            interval_minutes=60,
            expected_count=1,
            local_count=0,
            missing_count=1,
            missing_json='[{"media_key":"tmdb:86034:tv:S01E001"}]',
            result_json='{"status":"missing","run":"current"}',
            subscription_revision=revision,
        )
        self.assertTrue(current_committed)
        current = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert current is not None
        self.assertEqual(current["status"], "missing")
        self.assertIn('"run":"current"', current["result_json"])

    def test_soft_delete_hides_subscription_but_preserves_audit_rows(self) -> None:
        subscription_id = self._seed_subscription()
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "manual")
        assert run_id is not None
        seeded = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert seeded is not None
        self.assertTrue(media_subscriptions_repo.finalize_media_subscription_check(
            subscription_id, run_id, status="satisfied", run_status="satisfied", summary="已满足",
            payload={"status": "satisfied"}, interval_minutes=60, expected_count=1, local_count=1,
            missing_count=0, missing_json="[]", result_json='{"status":"satisfied"}',
            subscription_revision=int(seeded["revision"]),
        ))

        self.assertTrue(media_subscriptions_repo.delete_media_subscription(subscription_id))
        self.assertIsNone(media_subscriptions_repo.get_media_subscription(subscription_id))
        deleted = media_subscriptions_repo.get_media_subscription(subscription_id, include_deleted=True)
        assert (deleted) is not None
        self.assertEqual(int(deleted["enabled"]), 0)
        self.assertTrue(deleted["deleted_at"])
        runs = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["summary"], "已满足")

    def test_download_admission_deduplicates_same_media_key_and_reports_failure(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        media_key = "tmdb:86034:tv:S01E001"
        first_id, second_id = self._add_candidates(
            subscription_id, media_key=media_key, result_ids=("result-a", "result-b")
        )
        with patch(
            "app.modules.media_subscriptions.download_indexer_result_public",
            new=AsyncMock(return_value={"ok": True, "duplicate": False, "request_id": 0}),
        ), patch("app.modules.media_subscriptions.get_indexer_service", return_value=object()):
            first = asyncio.run(service.download_candidate(first_id, "guangya"))
            duplicate = asyncio.run(service.download_candidate(second_id, "guangya"))
        self.assertTrue(first["ok"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)

        other_key = "tmdb:86034:tv:S01E002"
        failed_candidate = seed_media_subscription_candidates(
            subscription_id,
            other_key,
            season=1,
            episode=2,
            candidates=[{
                "result_id": "result-failed",
                "site_id": "mikan",
                "site_name": "Mikan",
                "title": "失败资源",
                "relevance_score": 99,
                "download_state": "available",
            }],
            expires_at="2099-01-01 00:00:00",
        )[0]
        with patch(
            "app.modules.media_subscriptions.download_indexer_result_public",
            new=AsyncMock(return_value={"ok": False, "duplicate": False, "error": "下载器拒绝"}),
        ), patch("app.modules.media_subscriptions.get_indexer_service", return_value=object()):
            with self.assertRaises(MediaSubscriptionError) as ctx:
                asyncio.run(service.download_candidate(failed_candidate, "qb"))
        self.assertEqual(ctx.exception.code, "download_failed")
        with db.get_conn() as conn:
            failure = conn.execute(
                "SELECT status,error FROM media_download_admissions WHERE candidate_id=?",
                (failed_candidate,),
            ).fetchone()
        self.assertEqual(failure["status"], "failed")
        self.assertEqual(failure["error"], "下载器拒绝")

        detailed_key = "tmdb:86034:tv:S01E003"
        detailed_candidate = seed_media_subscription_candidates(
            subscription_id,
            detailed_key,
            season=1,
            episode=3,
            candidates=[{
                "result_id": "result-detailed-failure",
                "site_id": "mikan",
                "site_name": "Mikan",
                "title": "磁力解析失败资源",
                "relevance_score": 99,
                "download_state": "available",
            }],
            expires_at="2099-01-01 00:00:00",
        )[0]
        request_id, created = download_requests_repo.create_download_request(
            "candidate-detailed-failure", "magnet", title="磁力解析失败资源",
        )
        self.assertTrue(created)
        download_requests_repo.update_download_request(
            request_id,
            targets="guangya",
            status="failed",
            gy_status="failed",
            error="guangya: 磁力资源连续 4 次未解析到可验证文件列表 api_key=super-secret",
        )

        async def submit_failure(_service, _result_id, _target, *, admission_id, before_submit):
            self.assertEqual(await before_submit(), "")
            # 真实下载入口在副作用前绑定准入；替身也必须保留这一事务契约。
            download_requests_repo.bind_media_download_admission_request(admission_id, request_id)
            return {
                "ok": False, "duplicate": False, "request_id": request_id,
                "error": "下载提交失败",
            }

        with patch(
            "app.modules.media_subscriptions.download_indexer_result_public",
            new=AsyncMock(side_effect=submit_failure),
        ), patch("app.modules.media_subscriptions.get_indexer_service", return_value=object()):
            with self.assertRaises(MediaSubscriptionError) as detailed_ctx:
                asyncio.run(service.download_candidate(detailed_candidate, "guangya"))
        self.assertIn("连续 4 次未解析到可验证文件列表", str(detailed_ctx.exception))
        self.assertNotIn("super-secret", str(detailed_ctx.exception))
        self.assertIn("api_key=********", str(detailed_ctx.exception))
        with db.get_conn() as conn:
            detailed_failure = conn.execute(
                "SELECT status,error FROM media_download_admissions WHERE candidate_id=?",
                (detailed_candidate,),
            ).fetchone()
        self.assertEqual(detailed_failure["status"], "failed")
        self.assertIn("连续 4 次未解析到可验证文件列表", detailed_failure["error"])
        self.assertNotIn("super-secret", detailed_failure["error"])
        self.assertIn("api_key=********", detailed_failure["error"])

    def test_long_season_search_rotation_advances_wraps_and_survives_missing_cursor_item(self) -> None:
        missing = [
            _ExpectedMedia(
                media_key=f"tmdb:86034:tv:S01E{episode:03d}",
                season=1,
                episode=episode,
            )
            for episode in range(1, 25)
        ]
        first_cursor = {"revision": 3, "season": 1, "episode": 12}
        second_cursor = {"revision": 3, "season": 1, "episode": 24}
        first = _rotated_missing_targets(
            missing, None, revision=3, limit=12
        )
        second = _rotated_missing_targets(
            missing, first_cursor, revision=3, limit=12
        )
        wrapped = _rotated_missing_targets(
            missing, second_cursor, revision=3, limit=12
        )

        self.assertEqual([item.episode for item in first], list(range(1, 13)))
        self.assertEqual([item.episode for item in second], list(range(13, 25)))
        self.assertEqual([item.episode for item in wrapped], list(range(1, 13)))

        without_cursor_item = [item for item in missing if item.episode != 12]
        after_disappeared_cursor = _rotated_missing_targets(
            without_cursor_item, first_cursor, revision=3, limit=3
        )
        self.assertEqual([item.episode for item in after_disappeared_cursor], [13, 14, 15])

        reset_after_revision = _rotated_missing_targets(
            missing, first_cursor, revision=4, limit=3
        )
        self.assertEqual([item.episode for item in reset_after_revision], [1, 2, 3])

    def test_stale_revision_cancels_dispatch_before_external_download(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        candidate_id = self._add_candidates(
            subscription_id,
            media_key="tmdb:86034:tv:S01E001",
            result_ids=("stale",),
        )[0]
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert row is not None
        old_revision = int(row["revision"])
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key="tmdb:86034:tv:S01E001",
            tmdb_id="86034",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=old_revision,
        )
        assert isinstance(admission_id, int)

        service.update_subscription(subscription_id, {"action": "notify"})
        allowed = media_subscriptions_repo.begin_media_download_dispatch(
            admission_id,
            subscription_id=subscription_id,
            subscription_revision=old_revision,
        )
        self.assertFalse(allowed)
        with db.get_conn() as conn:
            admission = conn.execute(
                "SELECT status,error FROM media_download_admissions WHERE id=?",
                (admission_id,),
            ).fetchone()
        self.assertEqual(admission["status"], "cancelled")
        self.assertIn("配置已变更", admission["error"])

    def test_candidate_scope_and_unavailable_status_fail_closed(self) -> None:
        service = MediaSubscriptionService()
        first_id = self._seed_subscription(tmdb_id="86034")
        second_id = self._seed_subscription(tmdb_id="127532")
        candidate_id = self._add_candidates(
            second_id,
            media_key="tmdb:127532:tv:S01E001",
            result_ids=("other",),
        )[0]
        get_media_subscription_result_5 = media_subscriptions_repo.get_media_subscription(first_id)
        assert get_media_subscription_result_5 is not None
        claimed = media_subscriptions_repo.claim_media_download_admission(
            media_key="tmdb:127532:tv:S01E001",
            tmdb_id="127532",
            media_type="tv",
            subscription_id=first_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=int(get_media_subscription_result_5["revision"]),
        )
        self.assertEqual(claimed, 0)

        media_subscriptions_repo.update_media_subscription_candidate(candidate_id, status="expired")
        downloader = AsyncMock()
        with patch(
            "app.modules.media_subscriptions.download_indexer_result_public", downloader
        ):
            with self.assertRaises(MediaSubscriptionError) as ctx:
                asyncio.run(service.download_candidate(candidate_id, "guangya"))
        self.assertEqual(ctx.exception.code, "unavailable")
        downloader.assert_not_awaited()

    def test_cancelled_scheduler_never_submits_external_download(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        candidate_id = self._add_candidates(
            subscription_id,
            media_key="tmdb:86034:tv:S01E001",
            result_ids=("cancelled",),
        )[0]
        cancel_event = threading.Event()
        cancel_event.set()
        downloader = AsyncMock()
        with patch(
            "app.modules.media_subscriptions.download_indexer_result_public", downloader
        ):
            with self.assertRaises(MediaSubscriptionError) as ctx:
                asyncio.run(service.download_candidate(
                    candidate_id,
                    "guangya",
                    cancel_event=cancel_event,
                ))
        self.assertEqual(ctx.exception.code, "cancelled")
        downloader.assert_not_awaited()
        self.assertEqual(media_subscriptions_repo.list_active_media_download_admissions(subscription_id), [])

    def test_async_cancellation_marks_subscription_run_cancelled(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()

        with patch.object(
            service,
            "_check_tv",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(service.check_subscription(subscription_id))

        runs = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)
        self.assertEqual(runs[0]["status"], "cancelled")
        subscription = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert subscription is not None
        self.assertEqual(subscription["status"], "new")
        self.assertEqual(subscription["last_error"], "")
        self.assertIn(
            subscription_id,
            [int(row["id"]) for row in media_subscriptions_repo.list_due_media_subscriptions()],
        )
        reclaimed = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "retry")
        assert (reclaimed) is not None

    def test_cancel_event_releases_checking_lease_immediately(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        cancel_event = threading.Event()
        cancel_event.set()

        with self.assertRaises(MediaSubscriptionError) as ctx:
            asyncio.run(
                service.check_subscription(
                    subscription_id, trigger="scheduler", cancel_event=cancel_event
                )
            )

        self.assertEqual(ctx.exception.code, "cancelled")
        runs = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)
        self.assertEqual(runs[0]["status"], "cancelled")
        get_media_subscription_result_6 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_6 is not None
        self.assertEqual(get_media_subscription_result_6["status"], "new")
        self.assertIn(
            subscription_id,
            [int(row["id"]) for row in media_subscriptions_repo.list_due_media_subscriptions()],
        )

    def test_realtime_preview_is_read_only_and_never_auto_submits(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        media_subscriptions_repo.update_media_subscription_config(
            subscription_id,
            action="auto",
            download_target="guangya",
        )
        get_media_subscription_result_11 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_11 is not None
        before = dict(get_media_subscription_result_11)
        expected = _ExpectedMedia(
            media_key="tmdb:86034:tv:S01E003",
            season=1,
            episode=3,
            air_date="2026-08-21",
        )
        search_result = {
            "status": "success",
            "attempted_count": 1,
            "candidate_count": 1,
            "truncated": False,
            "items": [{
                "season": 1,
                "episode": 3,
                "label": "S01E03",
                "status": "success",
                "candidate_count": 1,
                "candidates": [{
                    "result_id": "abcdefghijklmnop",
                    "title": "平凡职业造就世界最强 S01E03",
                    "download_state": "ready",
                    "download_kinds": ["magnet"],
                    "relevance_score": 96,
                    "confidence": "high",
                    "match": "exact_episode",
                    "auto_eligible": True,
                }],
            }],
        }
        sources = [{
            "server_type": "jellyfin",
            "server_name": "Jellyfin",
            "status": "ready",
            "episodes": [(1, 1), (1, 2)],
            "truncated": False,
        }]
        sync_admissions = AsyncMock()
        download_candidate = AsyncMock()
        with patch(
            "app.modules.media_subscriptions.TMDBClient.detail_with_alternative_titles",
            return_value={"name": "平凡职业造就世界最强", "seasons": []},
        ), patch.object(
            service,
            "_expected_tv",
            new=AsyncMock(return_value=([expected], 0, set(), [])),
        ), patch(
            "app.modules.media_subscriptions.inspect_series_episode_sources",
            return_value=sources,
        ), patch.object(
            service,
            "_preview_search_missing_tv",
            new=AsyncMock(return_value=search_result),
        ), patch.object(
            service,
            "_sync_admissions",
            new=sync_admissions,
        ), patch.object(
            service,
            "download_candidate",
            new=download_candidate,
        ):
            result = asyncio.run(service.preview_subscription_updates(subscription_id))

        get_media_subscription_result_12 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_12 is not None
        after = dict(get_media_subscription_result_12)
        self.assertEqual(result["status"], "missing")
        self.assertEqual(result["missing"][0]["label"], "S01E03")
        self.assertEqual(result["resource_search"]["candidate_count"], 1)
        self.assertEqual(result["delivery"]["state"], "auto_eligible")
        self.assertIn("不会推送", result["delivery"]["summary"])
        self.assertEqual(before, after)
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id), [])
        self.assertEqual(media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=(), limit=50), [])
        sync_admissions.assert_not_awaited()
        download_candidate.assert_not_awaited()

    def test_stale_cancel_cannot_release_new_configuration(self) -> None:
        subscription_id = self._seed_subscription()
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "manual")
        assert (run_id) is not None
        get_media_subscription_result_7 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_7 is not None
        old_revision = int(get_media_subscription_result_7["revision"])
        service = MediaSubscriptionService()
        service.update_subscription(subscription_id, {"action": "notify"})

        self.assertFalse(
            media_subscriptions_repo.cancel_media_subscription_run(
                run_id,
                subscription_id=subscription_id,
                subscription_revision=old_revision,
                reason="旧检查已取消",
            )
        )
        current = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert current is not None
        self.assertEqual(current["action"], "notify")
        self.assertEqual(current["status"], "new")

    def test_stale_failed_check_preserves_new_configuration(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = self._seed_subscription()
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, "manual")
        assert (run_id) is not None
        get_media_subscription_result_8 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_8 is not None
        old_revision = int(get_media_subscription_result_8["revision"])
        service.update_subscription(subscription_id, {"action": "notify"})

        committed = media_subscriptions_repo.fail_media_subscription_check(
            subscription_id,
            run_id,
            interval_minutes=60,
            error="旧检查失败",
            subscription_revision=old_revision,
            last_search={"revision": old_revision, "season": 1, "episode": 3},
        )
        self.assertFalse(committed)
        current = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert current is not None
        self.assertEqual(current["action"], "notify")
        self.assertEqual(current["status"], "new")
        self.assertEqual(current["result_json"], "{}")
        with db.get_conn() as conn:
            run = conn.execute(
                "SELECT status FROM media_subscription_runs WHERE id=?", (run_id,)
            ).fetchone()
        self.assertEqual(run["status"], "cancelled")


class MediaSubscriptionHotspotTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_download_admissions")
            conn.execute("DELETE FROM media_subscription_candidates")
            conn.execute("DELETE FROM media_subscription_runs")
            conn.execute("DELETE FROM media_subscriptions")

    def _seed(self) -> tuple[int, int]:
        subscription_id = MediaSubscriptionTests._seed_subscription()
        candidate_id = MediaSubscriptionTests._add_candidates(
            subscription_id,
            media_key="tmdb:86034:tv:S01E001",
            result_ids=("hotspot",),
        )[0]
        get_media_subscription_result_9 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_9 is not None
        revision = int(get_media_subscription_result_9["revision"])
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key="tmdb:86034:tv:S01E001",
            tmdb_id="86034",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=revision,
        )
        assert admission_id is not None
        return subscription_id, admission_id

    def test_reconcile_admissions_uses_one_repository_boundary(self) -> None:
        subscription_id, admission_id = self._seed()
        updated = media_subscriptions_repo.reconcile_media_download_admissions(
            subscription_id,
            {"tmdb:86034:tv:S01E001"},
        )
        self.assertEqual(updated, 1)
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT status,completed_at,error FROM media_download_admissions WHERE id=?",
                (admission_id,),
            ).fetchone()
        self.assertEqual(row["status"], "completed")
        self.assertTrue(row["completed_at"])
        self.assertEqual(row["error"], "")

    def test_sync_admissions_is_offloaded_from_event_loop(self) -> None:
        service = MediaSubscriptionService()
        started = threading.Event()
        release = threading.Event()

        seen_kwargs: dict[str, int] = {}

        def blocking_reconcile(subscription_id, local_keys, **kwargs):
            seen_kwargs.update(kwargs)
            started.set()
            release.wait(timeout=2)
            return 0

        async def scenario():
            with patch(
                "app.repositories.media_subscriptions.reconcile_media_download_admissions",
                side_effect=blocking_reconcile,
            ):
                task = asyncio.create_task(
                    service._sync_admissions({"id": 7, "revision": 1}, set())
                )
                await asyncio.to_thread(started.wait, 1)
                ticked = False
                await asyncio.sleep(0)
                ticked = True
                release.set()
                await task
                return ticked

        self.assertTrue(asyncio.run(scenario()))
        self.assertEqual(seen_kwargs, {"expected_revision": 1})

    def test_expected_tv_stops_before_requesting_following_season(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = MediaSubscriptionTests._seed_subscription()
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        cancel_event = threading.Event()
        calls: list[int] = []

        def season_detail(tmdb_id: str, season: int):
            calls.append(season)
            cancel_event.set()
            return {"episodes": []}

        detail = {"seasons": [{"season_number": 1}, {"season_number": 2}]}
        with patch(
            "app.modules.media_subscriptions.TMDBClient.tv_season_detail",
            side_effect=season_detail,
        ):
            with self.assertRaises(MediaSubscriptionError) as ctx:
                asyncio.run(service._expected_tv(row, detail, cancel_event=cancel_event))
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertEqual(calls, [1])


class MediaSubscriptionAutoCandidateSelectionTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_download_admissions")
            conn.execute("DELETE FROM media_subscription_candidates")
            conn.execute("DELETE FROM media_subscriptions")

    @staticmethod
    def _seed_auto_subscription(media_type: str) -> tuple[int, object]:
        subscription_id = media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id="7",
            tmdb_id="7",
            media_type=media_type,
            title="测试媒体",
            year="2026",
            action="auto",
            download_target="qb",
        )
        return subscription_id, media_subscriptions_repo.get_media_subscription(subscription_id)

    @staticmethod
    def _item(result_id: str, *, season_episode: str = "") -> IndexerItem:
        return IndexerItem(
            result_id=result_id,
            site_id="site",
            site_name="站点",
            title=f"测试媒体 (2026) {season_episode} 1080p WEB-DL",
            size_text="1 GB",
            size_bytes=1_000_000_000,
            seeders=10,
            published_at=datetime(2026, 8, 16),
            download_state="ready",
            relevance_score=99,
        )

    def test_movie_auto_search_skips_refreshed_submitted_candidate(self) -> None:
        service = MediaSubscriptionService()
        subscription_id, row = self._seed_auto_subscription("movie")
        submitted_id = seed_media_subscription_candidates(
            subscription_id,
            "tmdb:7:movie",
            season=None,
            episode=None,
            candidates=[self._item("already-submitted").to_public_dict()],
            expires_at="2099-01-01 00:00:00",
        )[0]
        media_subscriptions_repo.update_media_subscription_candidate(submitted_id, status="submitted")
        aggregated = AggregatedIndexerResult(query="Fixture", page=1, items=[
            self._item("already-submitted"),
            self._item("available-next"),
        ], sites_attempted=("site",), sites_succeeded=("site",), errors=[], partial=False, cached=False)
        download = AsyncMock(return_value={"ok": True, "created": True})

        async def scenario() -> dict:
            with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                "app.modules.media_subscriptions.get_indexer_service",
                return_value=SimpleNamespace(search_media=lambda *_args, **_kwargs: object()),
            ), patch(
                "app.modules.media_subscriptions.run_indexer_awaitable",
                new=AsyncMock(return_value=aggregated),
            ), patch.object(service, "_ensure_active_check"), patch.object(
                service, "download_candidate", new=download
            ):
                return await check_resource_candidates(service, row, {}, [_ExpectedMedia("tmdb:7:movie")])

        checked = asyncio.run(scenario())
        self.assertEqual(checked["candidate_count"], 1)
        auto_submitted = checked["auto_submitted"]
        rows = media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=(), limit=20)
        by_result = {str(item["result_id"]): int(item["id"]) for item in rows}
        self.assertEqual(auto_submitted, 1)
        download.assert_awaited_once_with(
            by_result["available-next"],
            "qb",
            require_active_check=True,
            cancel_event=None,
        )
        get_media_subscription_candidate_result_4 = media_subscriptions_repo.get_media_subscription_candidate(submitted_id)
        assert get_media_subscription_candidate_result_4 is not None
        self.assertEqual(
            get_media_subscription_candidate_result_4["status"],
            "submitted",
        )

    def test_tv_auto_search_skips_refreshed_submitted_candidate(self) -> None:
        service = MediaSubscriptionService()
        subscription_id, row = self._seed_auto_subscription("tv")
        media_key = "tmdb:7:tv:S01E001"
        submitted, available = [
            replace(self._item(result_id, season_episode="S01E01"),
                    match_reasons=("title_exact", "year_match"), download_kinds=("magnet",))
            for result_id in ("candidate-already-submitted", "candidate-available-next")
        ]
        submitted_id = seed_media_subscription_candidates(
            subscription_id,
            media_key,
            season=1,
            episode=1,
            candidates=[submitted.to_public_dict()],
            expires_at="2099-01-01 00:00:00",
        )[0]
        media_subscriptions_repo.update_media_subscription_candidate(submitted_id, status="submitted")
        aggregated = AggregatedIndexerResult(
            query="Fixture", page=1, items=[submitted, available], sites_attempted=("site",),
            sites_succeeded=("site",), errors=[], partial=False, cached=False,
        )
        download = AsyncMock(return_value={"ok": True, "created": True})

        async def scenario() -> dict:
            with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                "app.modules.media_subscriptions.get_indexer_service",
                return_value=SimpleNamespace(search_media=lambda *_args, **_kwargs: object()),
            ), patch(
                "app.modules.media_subscriptions.run_indexer_awaitable",
                new=AsyncMock(return_value=aggregated),
            ), patch.object(service, "_ensure_active_check"), patch.object(
                service, "download_candidate", new=download
            ):
                return await check_resource_candidates(
                    service, row, {}, [_ExpectedMedia(media_key=media_key, season=1, episode=1)],
                )

        checked = asyncio.run(scenario())
        self.assertEqual(checked["candidate_count"], 1)
        auto_submitted = checked["auto_submitted"]
        rows = media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=(), limit=20)
        by_result = {str(item["result_id"]): int(item["id"]) for item in rows}
        self.assertEqual(auto_submitted, 1)
        download.assert_awaited_once_with(
            by_result[str(available.result_id)],
            "qb",
            require_active_check=True,
            cancel_event=None,
        )

    def test_auto_search_continues_after_candidate_loses_available_race(self) -> None:
        service = MediaSubscriptionService()
        subscription_id, row = self._seed_auto_subscription("movie")
        aggregated = AggregatedIndexerResult(query="Fixture", page=1, items=[self._item("first"), self._item("second")],
                                             sites_attempted=("site",), sites_succeeded=("site",))
        download = AsyncMock(side_effect=[
            MediaSubscriptionError("候选已提交", status_code=409, code="unavailable"),
            {"ok": True, "created": True},
        ])

        async def scenario() -> dict:
            with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                "app.modules.media_subscriptions.get_indexer_service",
                return_value=SimpleNamespace(search_media=lambda *_args, **_kwargs: object()),
            ), patch(
                "app.modules.media_subscriptions.run_indexer_awaitable",
                new=AsyncMock(return_value=aggregated),
            ), patch.object(service, "_ensure_active_check"), patch.object(
                service, "download_candidate", new=download
            ):
                return await check_resource_candidates(service, row, {}, [_ExpectedMedia("tmdb:7:movie")])

        checked = asyncio.run(scenario())
        auto_submitted = checked["auto_submitted"]
        self.assertEqual(auto_submitted, 1)
        self.assertEqual(download.await_count, 2)


class MediaSubscriptionCancellationBoundaryTests(IsolatedDatabaseTestCase):
    def test_reconcile_does_not_revive_admission_after_revision_change(self) -> None:
        subscription_id = MediaSubscriptionTests._seed_subscription()
        candidate_id = MediaSubscriptionTests._add_candidates(
            subscription_id,
            media_key="tmdb:86034:tv:S01E001",
            result_ids=("race",),
        )[0]
        get_media_subscription_result_10 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_10 is not None
        revision = int(get_media_subscription_result_10["revision"])
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key="tmdb:86034:tv:S01E001",
            tmdb_id="86034",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=revision,
        )
        self.assertTrue(
            media_subscriptions_repo.update_media_subscription_config(subscription_id, monitor_mode="future")
        )

        updated = media_subscriptions_repo.reconcile_media_download_admissions(
            subscription_id,
            {"tmdb:86034:tv:S01E001"},
            expected_revision=revision,
        )

        self.assertEqual(updated, 0)
        with db.get_conn() as conn:
            assert admission_id is not None
            status = conn.execute(
                "SELECT status FROM media_download_admissions WHERE id=?",
                (admission_id,),
            ).fetchone()["status"]
        self.assertEqual(status, "cancelled")

    def test_movie_search_propagates_revision_cancellation(self) -> None:
        service = MediaSubscriptionService()
        sid = MediaSubscriptionTests._seed_subscription(tmdb_id="7", media_type="movie")
        row = media_subscriptions_repo.get_media_subscription(sid)

        async def search(*_args):
            service.update_subscription(sid, {"action": "notify"})
            return SimpleNamespace(items=[])

        indexer = SimpleNamespace(search_media=AsyncMock(side_effect=search))
        async def scenario():
            with patch("app.modules.media_subscriptions.config.get_bool", return_value=True), patch(
                "app.modules.media_subscriptions.get_indexer_service", return_value=indexer,
            ), patch("app.modules.media_subscriptions.run_indexer_awaitable", new=lambda awaitable: awaitable):
                await check_resource_candidates(service, row, {}, [_ExpectedMedia("tmdb:7:movie")])

        with self.assertRaises(MediaSubscriptionError) as ctx:
            asyncio.run(scenario())
        self.assertEqual((ctx.exception.code, ctx.exception.status_code), ("cancelled", 409))
        indexer.search_media.assert_awaited_once()
        self.assertEqual(media_subscriptions_repo.list_media_subscription_candidates(sid, statuses=()), [])



class MediaSubscriptionTMDBLifecycleTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_download_admissions")
            conn.execute("DELETE FROM media_subscription_candidates")
            conn.execute("DELETE FROM media_subscription_runs")
            conn.execute("DELETE FROM media_subscriptions")

    def test_thread_owned_detail_client_closes_on_success_and_error(self) -> None:
        success = MagicMock()
        success.detail.return_value = {"id": 1}
        with patch("app.modules.media_subscriptions.TMDBClient", return_value=success):
            self.assertEqual(_tmdb_detail("1", "tv"), {"id": 1})
        success.close.assert_called_once_with()

        failed = MagicMock()
        failed.detail.side_effect = RuntimeError("upstream failed")
        with patch("app.modules.media_subscriptions.TMDBClient", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "upstream failed"):
                _tmdb_detail("1", "tv")
        failed.close.assert_called_once_with()

    def test_expected_tv_closes_owned_client(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = MediaSubscriptionTests._seed_subscription()
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        client = MagicMock()
        client.tv_season_detail.return_value = {
            "episodes": [{"episode_number": 1, "air_date": "2026-01-01"}],
        }
        detail = {"seasons": [{"season_number": 1}]}

        with patch("app.modules.media_subscriptions.TMDBClient", return_value=client):
            expected, future, unknown, unverified = asyncio.run(
                service._expected_tv(row, detail, require_active_check=False)
            )

        self.assertEqual(len(expected), 1)
        self.assertEqual((future, unknown), (0, set()))
        self.assertEqual(unverified, [])
        client.close.assert_called_once_with()

    def test_cancelled_expected_tv_waits_for_request_before_closing_client(self) -> None:
        service = MediaSubscriptionService()
        subscription_id = MediaSubscriptionTests._seed_subscription()
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        request_started = threading.Event()
        release_request = threading.Event()
        close_after_request = threading.Event()

        class Client:
            def tv_season_detail(self, _tmdb_id, _season):
                request_started.set()
                release_request.wait(timeout=2)
                return {"episodes": []}

            def close(self):
                if release_request.is_set():
                    close_after_request.set()

        async def scenario() -> None:
            with patch("app.modules.media_subscriptions.TMDBClient", return_value=Client()):
                task = asyncio.create_task(
                    service._expected_tv(
                        row,
                        {"seasons": [{"season_number": 1}]},
                        require_active_check=False,
                    )
                )
                await asyncio.to_thread(request_started.wait, 1)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                release_request.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(scenario())
        self.assertTrue(close_after_request.is_set())
