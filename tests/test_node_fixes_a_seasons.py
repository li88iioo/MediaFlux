"""完整季度范围：串行、有预算、取消及状态回归。"""
from __future__ import annotations

import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import database as db, sdk
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.modules.media_subscriptions import (
    MediaSubscriptionError,
    MediaSubscriptionService,
)
from tests.support import isolated_test_database


class SeasonCompletenessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(isolated_test_database())
        self.sid = media_subscriptions_repo.add_media_subscription(
            provider="tmdb", external_id="31", tmdb_id="31", media_type="tv", title="Long Show",
            monitor_mode="missing", action="auto", download_target="qb", check_interval_minutes=60,
        )
        self.calls = []
        self.season_count = 31
        self.inventory = [(i, 1) for i in range(1, 31)]
        owner = self
        class TMDB:
            def detail(self, *args):
                return {"name": "Long Show", "seasons": [{"season_number": i} for i in range(1, owner.season_count + 1)]}
            detail_with_alternative_titles = detail

            def tv_season_detail(self, tmdb_id, season):
                owner.calls.append(season)
                return {"episodes": [{"episode_number": 1, "air_date": "2020-01-01"}]}
        self.client = TMDB()
        self.enterContext(patch("app.modules.media_subscriptions.TMDBClient", return_value=self.client))
        self.close = self.enterContext(patch("app.modules.media_subscriptions.close_tmdb_client"))
        self.enterContext(patch(
            "app.modules.media_subscriptions.inspect_series_episode_sources",
            side_effect=lambda *a, **kw: [{"status": "ready", "truncated": False, "episodes": self.inventory}],
        ))
        self.enterContext(patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications"))
        self.enterContext(patch("app.modules.media_subscriptions.config.get_bool", return_value=True))
        self.enterContext(patch("app.modules.media_subscriptions.get_indexer_service", return_value=object()))
        self.search = self.enterContext(patch.object(
            MediaSubscriptionService, "_search_resources", new=AsyncMock(return_value=None),
        ))

    async def test_31st_season_is_included_on_repeated_checks(self):
        for _ in range(2):
            result = (await MediaSubscriptionService().check_subscription(self.sid))["result"]
            self.assertEqual(result["status"], "missing")
            self.assertEqual(result["expected_count"], 31)
            self.assertEqual(result["missing_count"], 1)
            self.assertEqual(result["missing"][0]["season"], 31)
        self.assertEqual(self.calls, list(range(1, 32)) * 2)
        self.assertEqual(self.search.await_count, 2)

    async def test_oversized_scope_explicitly_fails_without_partial_success_or_network(self):
        self.season_count = 101
        with self.assertRaises(MediaSubscriptionError) as error:
            await MediaSubscriptionService().check_subscription(self.sid)
        self.assertEqual(error.exception.code, "season_limit_exceeded")
        self.assertEqual(self.calls, [])
        get_media_subscription_result = media_subscriptions_repo.get_media_subscription(self.sid)
        assert get_media_subscription_result is not None
        self.assertEqual(get_media_subscription_result["status"], "error")
        self.search.assert_not_awaited()

    async def test_selected_seasons_allow_late_season_of_oversized_show(self):
        self.season_count = 101
        media_subscriptions_repo.update_media_subscription_config(self.sid, monitor_mode="selected", seasons_json="[99]")
        result = (await MediaSubscriptionService().check_subscription(self.sid))["result"]
        self.assertEqual(result["expected_count"], 1)
        self.assertEqual(result["missing"][0]["season"], 99)
        self.assertEqual(self.calls, [99])

    async def test_selected_seasons_keep_unverified_scope_until_tmdb_includes_it(self):
        service = MediaSubscriptionService()
        self.season_count = 1
        self.inventory = [(1, 1)]
        media_subscriptions_repo.update_media_subscription_config(
            self.sid, monitor_mode="selected", seasons_json="[1,2]",
        )

        async def check(status, unverified, missing):
            checked = await service.check_subscription(self.sid)
            preview = await service.preview_subscription_updates(self.sid, max_search_episodes=0)
            run = service.list_runs(subscription_id=self.sid)[0]
            self.assertEqual(checked["subscription"]["status"], status)
            self.assertEqual(run["status"], status)
            for payload in (checked["result"], checked["subscription"]["result"], run["payload"], preview):
                self.assertEqual(payload["status"], status)
                self.assertEqual(payload.get("unverified_seasons", []), unverified)
                self.assertEqual([item["season"] for item in payload["missing"]], missing)

        await check("inconclusive", [2], [])
        self.assertEqual(self.calls, [1, 1])
        self.search.assert_not_awaited()

        self.inventory = []
        await check("missing", [2], [1])
        self.search.assert_awaited_once()
        with patch.object(service, "_preview_search_missing_tv", new=AsyncMock(return_value={"status": "empty"})), patch(
            "app.modules.media_subscriptions.get_media_subscription_service", return_value=service,
        ):
            sdk_result = await asyncio.to_thread(sdk.subscriptions.check_updates, self.sid)
        self.assertEqual(sdk_result["status"], "partial")
        self.assertEqual(sdk_result["items"][0]["unverified_seasons"], [2])
        self.assertEqual([item["season"] for item in sdk_result["items"][0]["missing"]], [1])

        self.season_count = 2
        self.inventory = [(1, 1), (2, 1)]
        await check("satisfied", [], [])
        self.assertEqual(self.calls[-4:], [1, 2, 1, 2])

    async def test_selected_season_with_missing_episode_list_stays_unverified(self):
        self.season_count = 2
        media_subscriptions_repo.update_media_subscription_config(
            self.sid, monitor_mode="selected", seasons_json="[1,2]",
        )
        original = self.client.tv_season_detail
        with patch.object(self.client, "tv_season_detail", side_effect=lambda tmdb_id, season: (
            original(tmdb_id, season) if season == 1 else {"season_number": season, "episodes": []}
        )):
            result = (await MediaSubscriptionService().check_subscription(self.sid))["result"]
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["unverified_seasons"], [2])
        self.search.assert_not_awaited()

    async def test_undated_gap_only_blocks_uncovered_episodes(self):
        service = MediaSubscriptionService()
        episodes = [{"episode_number": n, "air_date": None if n == 2 else "2020-01-01"} for n in (1, 2, 3)]
        detail = {"seasons": [{"season_number": 1, "episode_count": 3}],
                  "last_episode_to_air": {"season_number": 1, **episodes[-1]}}
        with (
            patch("app.modules.media_subscriptions._tmdb_detail", return_value=detail),
            patch.object(self.client, "tv_season_detail", return_value={"season_number": 1, "episodes": episodes}),
        ):
            for inventory, status, missing in (
                ([1, 3], "inconclusive", []), ([1, 2, 3], "satisfied", []), ([1], "missing", [3]),
            ):
                with self.subTest(inventory=inventory):
                    self.inventory = [(1, n) for n in inventory]
                    live = await service.check_subscription(self.sid)
                    preview = await service.preview_subscription_updates(self.sid, max_search_episodes=0)
                    for view in (live["result"], preview, service.list_runs(subscription_id=self.sid)[0]["payload"]):
                        self.assertEqual(view["status"], status)
                        self.assertEqual(view["unknown_air_date_count"], 1)
                        self.assertEqual([item["episode"] for item in view["missing"]], missing)
                        if 2 not in inventory:
                            self.assertIn("日期未知", view["summary"])

    async def test_invalid_season_never_publishes_search_or_satisfied(self):
        service = MediaSubscriptionService()
        episode = {"episode_number": 1, "air_date": "2020-01-01"}
        second = {"episode_number": 2, "air_date": "2020-01-02"}
        detail = {
            "seasons": [{"season_number": 1, "episode_count": 2}],
            "last_episode_to_air": {"season_number": 1, **second},
        }
        self.inventory = [(1, 1)]
        for mode, season, episodes in (
            ("missing", 1, [episode]),
            ("missing", 2, [episode, second]),
            ("missing", 1, [episode, {**second, "season_number": 2}]),
            ("missing", 1, [episode, second, second]),
            ("selected", 1, [episode, {**second, "air_date": None}]),
            ("future", 1, []),
        ):
            with (
                self.subTest(mode=mode, season=season, episodes=episodes),
                patch("app.modules.media_subscriptions._tmdb_detail", return_value=detail),
                patch.object(self.client, "tv_season_detail", return_value={"season_number": season, "episodes": episodes}),
            ):
                media_subscriptions_repo.update_media_subscription_config(
                    self.sid, monitor_mode=mode, seasons_json="[1]" if mode == "selected" else "[]",
                )
                result = await service.check_subscription(self.sid)
                preview = await service.preview_subscription_updates(self.sid)
                for view in (result["result"], preview, service.list_runs(subscription_id=self.sid)[0]["payload"]):
                    self.assertEqual(view["status"], "inconclusive")
                    self.assertEqual(view["unverified_seasons"], [1])
                    self.assertEqual(view["missing_count"], 0)
                self.search.assert_not_awaited()

    async def test_partial_check_keeps_only_verified_seasons_and_specials(self):
        self.inventory = []
        media_subscriptions_repo.update_media_subscription_config(self.sid, include_specials=True)
        detail = {"seasons": [{"season_number": n, "episode_count": 1} for n in (0, 1, 2)]}
        original = self.client.tv_season_detail
        with (
            patch("app.modules.media_subscriptions._tmdb_detail", return_value=detail),
            patch.object(self.client, "tv_season_detail", side_effect=lambda tid, n: (
                {"episodes": []} if n == 1 else original(tid, n)
            )),
        ):
            result = (await MediaSubscriptionService().check_subscription(self.sid))["result"]
        self.assertEqual(result["unverified_seasons"], [1])
        self.assertEqual([item["season"] for item in result["missing"]], [0, 2])
        self.assertEqual(self.search.await_count, 2)

    async def test_time_budget_fails_instead_of_returning_partial_expected_set(self):
        with patch("app.modules.media_subscriptions.monotonic", Mock(side_effect=[0, 0, 61]), create=True):
            with self.assertRaises(MediaSubscriptionError) as error:
                await MediaSubscriptionService()._expected_tv(
                    media_subscriptions_repo.get_media_subscription(self.sid), self.client.detail(), require_active_check=False,
                )
        self.assertEqual(error.exception.code, "season_budget_exceeded")
        self.assertEqual(self.calls, [1])
        self.close.assert_called_once_with(self.client)

    async def test_cancel_after_first_season_stops_further_requests(self):
        cancel = threading.Event()
        original = self.client.tv_season_detail
        def cancelled(*args):
            result = original(*args)
            cancel.set()
            return result
        with patch.object(self.client, "tv_season_detail", side_effect=cancelled):
            with self.assertRaises(MediaSubscriptionError) as error:
                await MediaSubscriptionService().check_subscription(self.sid, cancel_event=cancel)
        self.assertEqual(error.exception.code, "cancelled")
        self.assertEqual(self.calls, [1])
        self.search.assert_not_awaited()

    async def test_100_seasons_are_serial_and_complete_at_hard_boundary(self):
        self.season_count = 100
        result = (await MediaSubscriptionService().check_subscription(self.sid))["result"]
        self.assertEqual(self.calls, list(range(1, 101)))
        self.assertEqual(result["expected_count"], 100)
        self.assertEqual(result["missing_count"], 70)

    async def test_unsupported_selected_season_fails_before_network(self):
        self.season_count = 101
        # 模拟历史坏配置；新的配置写入口已经禁止保存101季。
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET monitor_mode='selected',seasons_json='[101]' WHERE id=?", (self.sid,))
        with self.assertRaises(MediaSubscriptionError) as error:
            await MediaSubscriptionService().check_subscription(self.sid)
        self.assertEqual(error.exception.code, "unsupported_season")
        self.assertEqual(self.calls, [])
