"""失败源不能靠固定 ID 顺序永远占满 RSS 调度窗口。"""

from __future__ import annotations

from tests.support import assert_present

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import database as db
from app.repositories import rss as rss_repo
from app.modules import rss as rss_module
from app.modules import rss_scheduler as module
from app.modules.rss import MikanParser, rss_subscription_refresh_revision
from app.modules.rss_subscriptions import apply_change
from tests.support import isolated_test_database


class HeldThread:
    instances: list[HeldThread] = []
    fail_start = False

    def __init__(self, *, target, args, name, daemon):
        self.target, self.args, self.name = target, args, name

    def start(self):
        if self.fail_start:
            raise RuntimeError("cannot start thread")
        self.instances.append(self)

    def is_alive(self):
        return True


class RSSSchedulerProjectionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        HeldThread.instances = []
        HeldThread.fail_start = False
        self.enterContext(patch.object(module.threading, "Thread", HeldThread))
        self.enterContext(patch.object(module.RSSScheduler, "_notify_issue"))

    def test_due_projection_runs_bound_refresh_and_auto_download(self):
        bindings: tuple[tuple[str, int, int], ...] = (
            ("", 1, 0), ("123", 1, 0), ("123", 0, 0), ("123", 1, 1),
        )
        for action in ("subscribe", "download"):
            for tmdb_id, season, skip_existing in bindings:
                with self.subTest(action=action, tmdb_id=tmdb_id, season=season, skip_existing=skip_existing):
                    sid = rss_repo.add_rss_subscription(
                        "scheduled", "https://example.invalid/feed",
                        action=action, refresh_interval_minutes=10,
                        media_tmdb_id=tmdb_id, media_default_season=season,
                        skip_existing_episodes=skip_existing,
                    )
                    due = rss_repo.list_due_rss_subscriptions()
                    self.assertEqual([row["id"] for row in due], [sid])
                    self.assertEqual(
                        rss_subscription_refresh_revision(due[0]),
                        rss_subscription_refresh_revision(rss_repo.get_rss_subscription(sid)),
                    )
                    scheduler = module.RSSScheduler()
                    with patch.object(MikanParser, "parse", return_value=[]) as parse:
                        self.assertEqual(scheduler.run_due(), 1)
                        worker = HeldThread.instances.pop()
                        with patch.object(module.threading, "current_thread", return_value=worker):
                            worker.target(*worker.args)
                    parse.assert_called_once_with("https://example.invalid/feed")
                    self.assertTrue(assert_present(rss_repo.get_rss_subscription(sid))["last_refreshed_at"])
                    self.assertEqual(rss_repo.list_due_rss_subscriptions(), [])

    def test_due_filters_and_order_survive_media_binding_join(self):
        ids = [
            rss_repo.add_rss_subscription(
                f"feed-{index}", "https://example.invalid/feed",
                media_tmdb_id="123", refresh_interval_minutes=10,
            )
            for index in range(7)
        ]
        for sid, fields in zip(ids, (
            {"enabled": 0}, {"refresh_interval_minutes": 0},
            {"last_refreshed_at": "2026-11-17 12:00:00"},
            {"last_refreshed_at": "2026-11-17 11:50:00"},
            {"last_refreshed_at": "invalid"}, {"last_refreshed_at": ""}, {},
        )):
            rss_repo.update_rss_subscription(sid, fields)
        self.assertEqual(
            [row["id"] for row in rss_repo.list_due_rss_subscriptions("2026-11-17 12:00:00")],
            ids[3:],
        )


class RSSSchedulerFairnessAuditTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        HeldThread.instances = []
        HeldThread.fail_start = False
        self.enterContext(patch.object(module.threading, "Thread", HeldThread))
        self.enterContext(patch.object(module.RSSScheduler, "_notify_issue"))
        engine = self.enterContext(patch.object(module, "RSSEngine"))
        engine.return_value.refresh.return_value = {
            "error": "源不可用",
            "error_code": "all_sources_failed",
        }
        self.ids = [
            rss_repo.add_rss_subscription(
                f"feed-{index}",
                f"https://feed{index}.invalid/rss",
                refresh_interval_minutes=10,
            )
            for index in range(10)
        ]

    def drain(self):
        batch = list(HeldThread.instances)
        HeldThread.instances.clear()
        for worker in batch:
            with patch.object(module.threading, "current_thread", return_value=worker):
                worker.target(*worker.args)
        return [worker.args[0] for worker in batch]

    def test_permanently_failed_first_page_does_not_starve_later_subscriptions(self):
        scheduler = module.RSSScheduler()
        observed = []
        for _ in range(3):
            self.assertEqual(scheduler.run_due(), 4)
            observed += self.drain()
        self.assertEqual(set(observed), set(self.ids))
        self.assertEqual(observed[:10], self.ids)
        self.assertTrue(
            all(not assert_present(rss_repo.get_rss_subscription(i))["last_refreshed_at"] for i in self.ids)
        )

    def test_new_scheduler_resumes_after_persisted_last_admission(self):
        first = module.RSSScheduler()
        first.run_due()
        self.assertEqual(self.drain(), self.ids[:4])
        db.init_db()
        restarted = module.RSSScheduler()
        restarted.run_due()
        self.assertEqual(self.drain(), self.ids[4:8])

    def test_full_capacity_does_not_move_cursor_or_launch_duplicate_workers(self):
        scheduler = module.RSSScheduler()
        self.assertEqual(scheduler.run_due(), 4)
        self.assertEqual(scheduler.run_due(), 0)
        self.assertEqual(self.drain(), self.ids[:4])
        self.assertEqual(scheduler.run_due(), 4)
        self.assertEqual(self.drain(), self.ids[4:8])

    def test_thread_start_failure_leaves_admission_retryable(self):
        scheduler = module.RSSScheduler()
        HeldThread.fail_start = True
        with self.assertRaisesRegex(RuntimeError, "cannot start thread"):
            scheduler.run_due()
        self.assertFalse(scheduler._running_ids)
        self.assertFalse(scheduler._workers)
        HeldThread.fail_start = False
        scheduler.run_due()
        self.assertEqual(self.drain(), self.ids[:4])

    def test_deleted_cursor_row_and_invalid_historical_cursor_are_safe(self):
        scheduler = module.RSSScheduler()
        scheduler.run_due()
        self.drain()
        rss_repo.delete_rss_subscription(self.ids[3])
        scheduler.run_due()
        self.assertEqual(self.drain(), self.ids[4:8])
        for raw in ("not-an-integer", "-20", "999999999999999999"):
            with self.subTest(cursor=raw):
                db.kv_set("rss.scheduler.last_admitted_id", raw)
                scheduler = module.RSSScheduler()
                self.assertEqual(scheduler.run_due(), 4)
                self.assertEqual(self.drain(), [*self.ids[:3], self.ids[4]])


class RSSSchedulerRefreshBackoffTests(unittest.TestCase):
    sources = ("https://rss.invalid/first.xml", "https://rss.invalid/second.xml")
    interval = 17
    feed = (
        b'<rss version="2.0"><channel><title>Fixture</title><item>'
        b'<title>RSS recovery fixture</title><guid isPermaLink="false">recovered-entry</guid>'
        b'<link>https://rss.invalid/item</link></item></channel></rss>'
    )
    empty_feed = b'<rss version="2.0"><channel><title>Fixture</title></channel></rss>'

    def setUp(self) -> None:
        self.database_path = self.enterContext(isolated_test_database())
        self.clock = datetime(2026, 12, 11, 8)
        self.calls: list[str] = []
        self.feeds: dict[str, bytes] = {}
        self.enterContext(patch.object(db, "now", side_effect=self._timestamp))
        self.enterContext(patch.object(rss_module, "_fetch_rss_payload", side_effect=self._fetch))
        self.enterContext(patch("app.modules.telegram_notification_center.publish_notification_event", return_value=True))
        self.sid = rss_repo.add_rss_subscription(
            "Intermittent feed", "\n".join(self.sources), refresh_interval_minutes=self.interval,
        )
        self.scheduler = module.RSSScheduler()
        self.addCleanup(self.scheduler.stop)
        self.enterContext(patch.object(module, "get_rss_scheduler", return_value=self.scheduler))

    def _timestamp(self) -> str:
        return self.clock.isoformat(sep=" ", timespec="seconds")

    def _fetch(self, url: str, **_options) -> tuple[bytes, dict[str, str]]:
        self.calls.append(url)
        if url not in self.feeds:
            raise TimeoutError("fixture feed unavailable")
        return self.feeds[url], {"content-type": "application/rss+xml"}

    def _tick(self, *expected_urls: str) -> None:
        before = len(self.calls)
        admitted = self.scheduler.run_due()
        # Join real workers before advancing the clock or reading their committed writes.
        with self.scheduler._lock:
            workers = list(self.scheduler._workers.values())
        for worker in workers:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), f"RSS worker did not finish: {worker.name}")
        self.assertEqual(admitted, int(bool(expected_urls)), self.calls[before:])
        self.assertEqual(self.calls[before:], list(expected_urls))

    def _refresh(self) -> dict:
        engine = rss_module.RSSEngine()
        try:
            return engine.refresh(self.sid)
        finally:
            engine.close()

    def test_failed_sources_back_off_at_each_deadline_and_survive_restart(self):
        self._tick(*self.sources)
        failed_at = self.clock
        self.assertIsNone(assert_present(rss_repo.get_rss_subscription(self.sid))["last_refreshed_at"])

        self.assertTrue(self.scheduler.stop())
        db.configure_database(self.database_path, test_mode=True)
        db.init_db()
        self.scheduler = module.RSSScheduler()
        self.addCleanup(self.scheduler.stop)
        self.clock += timedelta(minutes=1)
        self._tick()

        healthy_url = "https://rss.invalid/healthy.xml"
        self.feeds[healthy_url] = self.feed
        healthy = rss_repo.add_rss_subscription(
            "Healthy feed", healthy_url, refresh_interval_minutes=24 * 60,
        )
        self._tick(healthy_url)
        self.assertEqual(rss_repo.list_rss_entries(healthy).total, 1)

        for attempt, minutes in enumerate((5, 10, 20, 40, 60, 60), start=1):
            with self.subTest(attempt=attempt, minutes=minutes):
                self.clock = failed_at + timedelta(minutes=minutes, seconds=-1)
                self._tick()
                self.clock += timedelta(seconds=1)
                self._tick(*self.sources)
                failed_at = self.clock
                self.assertIsNone(assert_present(rss_repo.get_rss_subscription(self.sid))["last_refreshed_at"])

    def test_manual_success_during_backoff_restores_normal_interval_and_resets_delay(self):
        self._tick(*self.sources)
        self.clock += timedelta(minutes=1)
        self._tick()
        self.calls.clear()
        failed_manual = self._refresh()
        self.assertEqual(failed_manual["error_code"], "all_sources_failed")
        self.assertEqual(failed_manual["failed_sources"], 2)
        self.assertEqual(self.calls, list(self.sources))

        # An actual manual failure also advances the delay. One second before its
        # ten-minute deadline, an explicit refresh can still fetch a recovered feed.
        self.clock += timedelta(minutes=10, seconds=-1)
        self._tick()
        self.feeds.update({self.sources[0]: self.feed, self.sources[1]: self.empty_feed})
        self.calls.clear()
        self.assertEqual(self._refresh()["new"], 1)
        self.assertEqual(self.calls, list(self.sources))
        recovered_at = self._timestamp()
        current = assert_present(rss_repo.get_rss_subscription(self.sid))
        self.assertEqual(current["last_refreshed_at"], recovered_at)
        self.assertEqual(current["refresh_interval_minutes"], self.interval)

        self.feeds.clear()
        self.clock += timedelta(minutes=self.interval, seconds=-1)
        self._tick()
        self.clock += timedelta(seconds=1)
        self._tick(*self.sources)
        self.clock += timedelta(minutes=5, seconds=-1)
        self._tick()
        self.clock += timedelta(seconds=1)
        self._tick(*self.sources)
        self.assertEqual(assert_present(rss_repo.get_rss_subscription(self.sid))["last_refreshed_at"], recovered_at)

    def test_editing_source_allows_retry_during_previous_backoff(self):
        self._tick(*self.sources)
        self.clock += timedelta(minutes=1)
        self._tick()

        replacement = "https://rss.invalid/replacement.xml"
        self.feeds[replacement] = self.feed
        changed = apply_change("update", {
            "subscription_id": self.sid, "urls": f"{replacement}\n{self.sources[1]}",
        })
        self.assertTrue(changed["ok"], changed)
        self._tick(replacement, self.sources[1])
        self.assertEqual(rss_repo.list_rss_entries(self.sid).total, 1)
        self.assertEqual(assert_present(rss_repo.get_rss_subscription(self.sid))["last_refreshed_at"], self._timestamp())

    def test_same_second_interval_edit_during_failed_fetch_does_not_defer_new_config(self):
        before = assert_present(rss_repo.get_rss_subscription(self.sid))
        updates: list[dict] = []

        def edit_then_fail(url: str, **options):
            if url == self.sources[0]:
                updates.append(apply_change("update", {
                    "subscription_id": self.sid, "refresh_interval_minutes": 3,
                }))
            return self._fetch(url, **options)

        with patch.object(rss_module, "_fetch_rss_payload", side_effect=edit_then_fail):
            result = self._refresh()
        self.assertEqual(self.calls, list(self.sources))
        self.assertEqual(len(updates), 1)
        self.assertTrue(updates[0]["ok"], updates)
        changed = assert_present(rss_repo.get_rss_subscription(self.sid))
        self.assertEqual(changed["updated_at"], before["updated_at"])
        self.assertEqual(changed["refresh_interval_minutes"], 3)
        self.assertEqual(result, {"error": rss_module.RSS_REFRESH_CONFLICT_ERROR, "conflict": True})

        self.feeds.update({self.sources[0]: self.feed, self.sources[1]: self.empty_feed})
        self._tick(*self.sources)
        self.assertEqual(rss_repo.list_rss_entries(self.sid).total, 1)
