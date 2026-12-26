"""个人日历跨来源合并、缓存与可核实边界。"""
from __future__ import annotations

import json
import threading
from collections import Counter
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.indexers.config import MIKAN_MIRROR_URL, MIKAN_URL
from app.main import create_app
from app.modules import subscription_calendar as calendar
from app.modules.media_identity import build_media_key
from app.repositories import discovery, media_subscriptions, rss
from tests.support import IsolatedDatabaseTestCase
from tests.test_config_empty_values_api import login


def facts(episodes=(), *, complete=True, inventory=()):
    return {
        "episodes": [{"season": season, "episode": episode, "name": "启程", "air_date": day}
                     for season, episode, day in episodes],
        "inventory": set(inventory), "inventory_complete": complete, "schedule_complete": True,
        "issues": [] if complete else ["库存未完整读取"], "status": "", "title": "星海",
    }


class CalendarTests(IsolatedDatabaseTestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(create_app(start_background=False)))
        with db.get_conn() as conn:
            for table in ("rss_entries", "rss_items", "media_watchlist", "media_subscriptions"):
                conn.execute(f"DELETE FROM {table}")
        self.enterContext(patch.object(calendar, "calendar_dates", return_value=("2026-12-20", "2026-12-14")))
        self.platform = self.enterContext(patch.object(calendar, "get_calendar_service")).return_value
        self.platform.get_week.return_value = {"days": []}
        self.read = self.enterContext(patch.object(calendar, "read_series_schedule", return_value=facts()))
        self.path = "/api/subscriptions/calendar"

    def snapshot(self, **params):
        response = self.client.get(self.path, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_login_strict_windows_and_empty_collection(self):
        self.assertEqual(self.client.get(self.path).status_code, 401)
        login(self.client)
        for params in ({"day": "2026-02-29"}, {"day": "20261201"}, {"view": "year"}):
            self.assertEqual(self.client.get(self.path, params=params).status_code, 400)
        discovery.add_media_watchlist("tmdb", "42", "movie", "电影")
        for view, day, start, end in (
            ("week", "2027-01-01", "2026-12-28", "2027-01-03"),
            ("month", "2028-02-28", "2028-02-01", "2028-02-29"),
        ):
            result = self.snapshot(view=view, day=day)
            self.assertEqual((result["start"], result["end"]), (start, end))
            self.assertEqual(result["series"], {})
        self.read.assert_not_called()

    def test_rss_and_favorites_alone_merge_by_episode_and_separate_release_dates(self):
        login(self.client)
        discovery.add_media_watchlist("tmdb", "42", "tv", "星海")
        discovery.add_media_watchlist("douban", "42", "tv", "同名待关联")
        feed = rss.add_rss_subscription("追番组", "https://example.invalid/feed", media_tmdb_id="42")
        other_feed = rss.add_rss_subscription("字幕组", "https://example.invalid/alt", media_tmdb_id="42")
        entries = []
        for index, day in enumerate((18, 18, 19)):
            entries.append(rss.add_rss_entry_with_media(
                feed, f"版本 {index}", f"key-{index}", pub_date=f"2026-12-{day}T03:30:00Z",
                tmdb_id="42", media_key=build_media_key("42", "tv", 1, 11), season=1, episode=11,
                payload=json.dumps({"link": f"{MIKAN_URL}Home/Episode/{index + 1:040x}"}),
            ))
        latest = rss.add_rss_entry_with_media(
            other_feed, "晚间字幕", "key-late", pub_date="2026-12-18T12:30:00Z",
            tmdb_id="42", media_key=build_media_key("42", "tv", 1, 11), season=1, episode=11,
            payload=json.dumps({"link": f"{MIKAN_URL}Home/Episode/{4:040x}"}),
        )
        self.read.return_value = facts([(1, 11, "2026-12-18"), (1, 12, "2026-12-18")], inventory={(1, 11)})
        self.platform.get_week.return_value = {"days": [{"date": "2026-12-18", "items": [
            {"tmdb_id": "42", "source_name": "腾讯视频", "events": [
                {"date": "2026-12-18", "update_time": "10:00", "audience": "member"},
            ]},
        ]}]}
        data = self.snapshot()
        self.platform.get_week.assert_called_with(cache_only=True)
        first, second, release = data["events"]
        self.assertEqual((first["kind"], first["state"], first["rss_count"]), ("air", "present", 3))
        self.assertEqual(first["rss_releases"], [
            {"id": feed, "name": "追番组", "count": 2, "published_at": "2026-12-18 11:30:00"},
            {"id": other_feed, "name": "字幕组", "count": 1, "published_at": "2026-12-18 20:30:00"},
        ])
        self.assertTrue(first["poster_url"].endswith(f"/{latest['id']}/poster"))
        self.assertEqual(first["poster_fallback_ids"], [entries[1]["id"], entries[0]["id"]])
        self.assertEqual(first["times"], ["腾讯视频会员 10:00"])
        self.assertEqual(first["sources"], ["watchlist", "rss"])
        self.assertEqual(second["state"], "missing")
        self.assertEqual((release["kind"], release["published_at"]), ("rss", "2026-12-19 11:30:00"))
        self.assertEqual(len(data["unscheduled"]), 1)
        self.assertEqual(data["series"][data["unscheduled"][0]["key"]]["title"], "同名待关联")
        media_subscriptions.add_media_subscription(
            provider="tmdb", external_id="42", tmdb_id="42", media_type="tv", title="星海",
            monitor_mode="selected", seasons=[2],
        )
        self.assertEqual(self.snapshot()["events"][0]["sources"], ["watchlist", "rss"])
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.read.call_args.args, ("42", date(2026, 12, 14), date(2026, 12, 20)))
        self.assertEqual(self.read.call_args.kwargs["selected_seasons"], (2,))
        self.snapshot(refresh=True)
        self.assertEqual(self.read.call_count, 3)

    def test_selected_seasons_unknown_inventory_and_unbound_rss(self):
        login(self.client)
        media_subscriptions.add_media_subscription(
            provider="tmdb", external_id="42", tmdb_id="42", media_type="tv", title="长篇剧",
            monitor_mode="selected", seasons=[2], include_specials=True,
        )
        feed = rss.add_rss_subscription("混合源", "https://example.invalid/feed")
        rss.add_rss_entry_with_media(feed, "未绑定作品", "unbound", pub_date="2026-12-15")
        self.read.return_value = facts([(1, 1, "2026-12-14"), (2, 1, "2026-12-16"),
                                       (0, 2, "2026-12-18")], complete=False)
        data = self.snapshot()
        self.assertEqual([(item["season"], item["state"]) for item in data["events"]], [
            (2, "unknown"), (0, "unknown"), (None, "unknown"),
        ])
        self.assertEqual(data["events"][-1]["kind"], "rss")
        self.assertEqual(data["issues"], [{"key": "42", "messages": ["库存未完整读取"]}])
        self.assertTrue(self.read.call_args.kwargs["include_specials"])

    def test_concurrent_refresh_reuses_inflight_read_and_deleted_show_stays_deleted(self):
        login(self.client)
        discovery.add_media_watchlist("tmdb", "99", "tv", "等待中")
        gate = threading.Event()
        self.addCleanup(gate.set)

        def slow(*args, **kwargs):
            gate.wait(4)
            return facts()

        self.read.side_effect = slow
        self.assertEqual(self.snapshot()["pending"], 1)
        self.assertEqual(self.snapshot(refresh=True)["pending"], 1)
        self.read.assert_called_once()
        discovery.delete_media_watchlist("tmdb", "99", "tv")
        gate.set()
        self.assertEqual(self.snapshot()["series"], {})

    def test_quiet_ended_series_and_unbound_feeds_do_not_duplicate_schedule_notes(self):
        login(self.client)
        for identity in range(1, 6):
            discovery.add_media_watchlist("tmdb", str(identity), "tv", f"作品 {identity}", poster_key="cover.jpg")
        media_subscriptions.add_media_subscription(
            provider="tmdb", external_id="3", tmdb_id="3", media_type="tv", title="第三部",
        )
        feed = rss.add_rss_subscription("混合 RSS", "https://example.invalid/feed")
        rss.add_rss_entry_with_media(feed, "发布", "release", pub_date="2026-12-15")

        def read(identity, *args, **kwargs):
            row = facts([(1, 12, "2026-12-16")] if identity == "3" else [])
            row["status"] = {"1": "Ended", "2": "Canceled", "3": "Ended"}.get(identity, "Returning Series")
            if identity in ("1", "4"):
                row.update(schedule_complete=False, issues=["TMDB 部分分集缺少确切播出日期"])
            return row

        self.read.side_effect = read
        data = self.snapshot()
        if data["pending"]:
            data = self.snapshot()
        self.assertEqual(data["pending"], 0)
        self.assertEqual([item["key"] for item in data["unscheduled"]], ["5"])
        self.assertEqual([item["key"] for item in data["issues"]], ["4"])
        self.assertEqual([item["key"] for item in data["events"]], ["3", f"rss-{feed}"])
        self.assertTrue(data["series"]["3"]["poster_url"].startswith("/api/subscriptions/poster/tmdb/"))
        self.assertEqual(len(data["series"]), 6)

    def test_mixed_feed_poster_only_uses_public_episode_and_its_own_verified_image(self):
        self.assertEqual(self.client.get(self.path + "/rss/1/poster").status_code, 401)
        login(self.client)
        feed = rss.add_rss_subscription("蜜柑", "https://example.invalid/feed")
        identifiers = ["a" * 40, "b" * 40]
        for n, (base, value) in enumerate(zip((MIKAN_MIRROR_URL, MIKAN_URL), identifiers, strict=True)):
            rss.add_rss_entry_with_media(
                feed, f"[ANi] Fiction / 星海{n} - 12 [1080P]", f"mixed-{n}", pub_date="2026-12-20",
                payload=json.dumps({
                    "link": f"{base}Home/Episode/{value}?token=secret", "torrent_url": "magnet:?xt=secret",
                    "series_title": f"星海{n}", "episode": "E12", "resolution": "1080p",
                }),
            )
        with patch("app.discovery.calendar.poster_http.CalendarHttp.get_text") as detail, patch(
            "app.routes.discovery_image.fetch_platform_poster", return_value=(b"image", "image/jpeg"),
        ) as image:
            data = self.snapshot()
            self.read.assert_not_called()
            detail.assert_not_called()
            self.assertFalse(any(key in str(data) for key in ["secret", "magnet:", *identifiers]))
            first, second = data["events"]
            self.assertNotEqual(first["poster_url"], second["poster_url"])
            for n, event in enumerate(data["events"]):
                self.assertEqual((event["release_title"], event["release_episode"]), (f"星海{n}", "E12"))
                self.assertIsNone(event["episode"])
                self.assertEqual(event["state"], "unknown")
                asset = f"/images/Bangumi/202610/1234567{n}.jpg"
                detail.return_value = (
                    f'<div class="bangumi-poster" style="background-image: url(\'{asset}?width=400\')"></div>'
                    f'<a class="episode-btn" href="/Download/20261220/{identifiers[n]}.torrent"></a>'
                )
                response = self.client.get(event["poster_url"])
                self.assertEqual(response.content, b"image")
                self.assertIn("private", response.headers["cache-control"])
                detail.assert_awaited_with(MIKAN_URL + "Home/Episode/" + identifiers[n])
                image.assert_awaited_with("mikan", MIKAN_URL.split("/")[2] + asset)
            self.assertEqual(self.client.get(first["poster_url"]).status_code, 404)  # 返回了另一个分集
            self.assertEqual(self.client.get(first["poster_url"] + "?url=other").status_code, 400)
            self.assertEqual(image.await_count, 2)
            rss.delete_rss_subscription(feed)
            self.assertEqual(self.client.get(first["poster_url"]).status_code, 404)
            self.assertEqual(detail.await_count, 3)

    def test_non_mikan_and_legacy_payloads_keep_release_without_fetching_or_binding(self):
        login(self.client)
        feed = rss.add_rss_subscription("合集", "https://example.invalid/feed")
        for n, raw in enumerate((
            "old", "[]", '{"link": []}',
            json.dumps({"link": f"{MIKAN_URL}Home/Episode/../{'b' * 40}", "episode": "S2024E01"}),
            json.dumps({"link": f"https://mikanani.me.invalid/Home/Episode/{'a' * 40}", "series_title": "另一部"}),
        )):
            rss.add_rss_entry_with_media(feed, f"原始发布 {n}", f"rss-{n}", pub_date="2026-12-20", payload=raw)
        with patch("app.discovery.calendar.poster_http.CalendarHttp.get_text") as detail:
            data = self.snapshot()
            self.assertEqual([row["name"] for row in data["events"]], [f"原始发布 {n}" for n in range(5)])
            for row in data["events"]:
                self.assertTrue({"poster_url", "release_title", "release_episode"}.isdisjoint(row))
            self.assertEqual(data["unscheduled"], [])
            detail.assert_not_called()
            self.read.assert_not_called()

    def test_more_than_one_batch_is_complete_and_a_single_failure_is_local(self):
        login(self.client)
        for i in range(1, 12):
            discovery.add_media_watchlist("tmdb", str(i), "tv", f"剧集 {i}")

        def read(identity, *args, **kwargs):
            if identity == "3":
                raise RuntimeError("private provider detail")
            result = facts([(1, 1, "2026-12-20")])
            if identity in ("1", "2"):
                result["episodes"][0]["aired"] = identity == "1"
            return result

        self.read.side_effect = read
        data = self.snapshot()
        self.assertGreater(data["pending"], 0)
        for _ in range(4):
            if not data["pending"]:
                break
            data = self.snapshot()
        self.assertEqual(data["pending"], 0)
        self.assertEqual(self.read.call_count, 11)
        self.assertEqual(len(data["events"]), 10)
        by_id = {row["key"]: row["state"] for row in data["events"]}
        self.assertEqual((by_id["1"], by_id["2"], by_id["4"]), ("missing", "upcoming", "today"))
        self.assertEqual(data["issues"][0]["key"], "3")
        self.assertNotIn("private provider detail", str(data))

    def test_slow_window_reaches_last_batch_and_then_expires_as_a_whole(self):
        login(self.client)
        for identity in range(1, 25):
            discovery.add_media_watchlist("tmdb", str(identity), "tv", f"剧集 {identity}")
        now = 0.0
        self.enterContext(patch.object(calendar, "time", SimpleNamespace(monotonic=lambda: now)))
        self.read.return_value = facts([(1, 1, "2026-12-20")])

        result = self.snapshot()
        for now in range(301, 6 * 301, 301):
            result = self.snapshot()

        self.assertEqual(result["pending"], 0)
        self.assertEqual({row["key"] for row in result["events"]}, {str(i) for i in range(1, 25)})
        self.assertEqual(Counter(call.args[0] for call in self.read.call_args_list),
                         Counter(str(i) for i in range(1, 25)))
        now += 299
        self.assertEqual(self.snapshot()["pending"], 0)
        self.assertEqual(self.read.call_count, 24)
        now += 2
        self.assertEqual(self.snapshot()["pending"], 20)
        self.assertEqual(self.read.call_count, 28)
