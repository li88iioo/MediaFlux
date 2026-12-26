from __future__ import annotations

import asyncio
import json
import re
import socket
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import httpx
from fastapi.testclient import TestClient

from app import database as db
from app.repositories import rss as rss_repo
from app.bot import handlers
from app.main import create_app
from app.modules.rss import (
    RSS_REFRESH_BUSY_ERROR,
    RSS_REFRESH_CONFLICT_ERROR,
    MikanParser,
    RSSEngine,
    RSSEntry,
    rss_subscription_refresh_revision,
    validate_rss_source_url,
    validate_rss_source_urls,
)
from app.modules.rss_scheduler import RSSScheduler
from app.notifier import render_event
from tests.support import IsolatedDatabaseTestCase, assert_present


class RSSRefreshCommitTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM rss_entries")
            conn.execute("DELETE FROM rss_items")
        self.entries = [
            RSSEntry(title=f"Series A E0{episode}", guid=f"guid-{episode}",
                     episode=f"E0{episode}", series_title="Series A")
            for episode in (1, 2)
        ]
        self.engine = RSSEngine()
        self.addCleanup(self.engine.close)
        self.engine.parser.parse = Mock(return_value=self.entries)
        self.engine._bound_tv_title_keys = Mock(return_value=({"seriesa"}, True))
        self.engine._existing_library_episodes = Mock(return_value=(
            {(1, 2)}, {"sources": 1, "ready": 1, "unavailable": 0, "truncated": 0},
        ))

    def _subscription(self) -> int:
        sid = rss_repo.add_rss_subscription(
            "C03", "https://example.invalid/old", action="download",
            media_tmdb_id="105556", skip_existing_episodes=1,
        )
        rss_repo.update_rss_subscription(sid, {"last_refreshed_at": "2000-01-01 00:00:00"})
        return sid

    @staticmethod
    def _stored_state() -> dict:
        with db.get_conn() as conn:
            return {
                table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("rss_items", "rss_media_bindings", "rss_entries", "rss_entry_media")
            }

    def test_configuration_changed_during_fetch_rejects_entire_snapshot(self):
        for changes in (
            {"urls": "https://example.invalid/new"},
            {"exclude_keywords": "Series"},
            {"gy_target_dir": "new-destination"},
            {"enabled": 0},
            {"media_tmdb_id": "105557"},
            {"media_default_season": 0},
            {"skip_existing_episodes": 0},
        ):
            for explicit_revision in (False, True):
                with self.subTest(changes=changes, explicit_revision=explicit_revision):
                    # 同秒修改也必须由配置内容识别，不能只比较 updated_at。
                    with patch("app.database.now", return_value="2000-01-01 00:00:00"):
                        sid = self._subscription()
                        revision = rss_subscription_refresh_revision(rss_repo.get_rss_subscription(sid))

                        def parse(_url):
                            rss_repo.update_rss_subscription(sid, changes)
                            return self.entries

                        self.engine.parser.parse = Mock(side_effect=parse)
                        result = self.engine.refresh(
                            sid, expected_revision=revision if explicit_revision else "",
                        )
                    self.assertEqual(result, {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True})
                    current = assert_present(rss_repo.get_rss_subscription(sid))
                    self.assertEqual(current["last_refreshed_at"], "2000-01-01 00:00:00")
                    for key, value in changes.items():
                        self.assertEqual(current[key], value)
                    self.assertEqual(self._stored_state()["rss_entries"], [])
                    self.assertEqual(self._stored_state()["rss_entry_media"], [])

    def test_deletion_during_fetch_rejects_empty_and_nonempty_responses(self):
        for entries in ([], self.entries):
            for explicit_revision in (False, True):
                with self.subTest(entries=len(entries), explicit_revision=explicit_revision):
                    sid = self._subscription()
                    revision = rss_subscription_refresh_revision(rss_repo.get_rss_subscription(sid))

                    def parse(_url):
                        rss_repo.delete_rss_subscription(sid)
                        return entries

                    self.engine.parser.parse = Mock(side_effect=parse)
                    result = self.engine.refresh(
                        sid, expected_revision=revision if explicit_revision else "",
                    )
                    self.assertEqual(result, {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True})
                    self.assertIsNone(rss_repo.get_rss_subscription(sid))
                    self.assertTrue(all(not rows for rows in self._stored_state().values()))

    def test_empty_feed_does_not_mark_changed_configuration_refreshed(self):
        sid = self._subscription()

        def parse(_url):
            rss_repo.update_rss_subscription(sid, {"urls": "https://example.invalid/new"})
            return []

        self.engine.parser.parse = Mock(side_effect=parse)
        result = self.engine.refresh(sid)
        self.assertEqual(result, {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True})
        self.assertEqual(assert_present(rss_repo.get_rss_subscription(sid))["last_refreshed_at"], "2000-01-01 00:00:00")

    def test_configuration_changes_during_network_identification_are_fenced(self):
        for stage in ("_bound_tv_title_keys", "_existing_library_episodes"):
            for deleted in (False, True):
                with self.subTest(stage=stage, deleted=deleted):
                    sid = self._subscription()

                    def identify(_tmdb_id):
                        if deleted:
                            rss_repo.delete_rss_subscription(sid)
                        else:
                            rss_repo.update_rss_subscription(sid, {"media_default_season": 2})
                        return getattr(self.engine, stage).return_value

                    # 回调通过独立连接修改配置，证明识别请求期间未持有写事务。
                    with patch.object(
                        self.engine, stage, side_effect=identify,
                        return_value=getattr(self.engine, stage).return_value,
                    ):
                        result = self.engine.refresh(sid)
                    self.assertEqual(result, {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True})
                    current = rss_repo.get_rss_subscription(sid)
                    if deleted:
                        self.assertIsNone(current)
                    else:
                        assert current is not None
                        self.assertEqual(current["media_default_season"], 2)
                        self.assertEqual(current["last_refreshed_at"], "2000-01-01 00:00:00")
                    self.assertEqual(self._stored_state()["rss_entries"], [])

    def test_cancellation_stops_sources_and_rolls_back_all_refresh_writes(self):
        for stage in ("parse", "_bound_tv_title_keys", "_existing_library_episodes", "entry", "marker"):
            with self.subTest(stage=stage):
                sid = self._subscription()
                rss_repo.update_rss_subscription(sid, {"urls": "https://example.invalid/first\nhttps://example.invalid/second"})
                before = self._stored_state()
                cancelled = False

                def check_cancelled():
                    if cancelled:
                        raise asyncio.CancelledError()

                if stage == "parse":
                    target, name = self.engine.parser, "parse"
                elif stage in {"entry", "marker"}:
                    target, name = rss_repo, "add_rss_entry_with_media" if stage == "entry" else "update_rss_subscription"
                else:
                    target, name = self.engine, stage
                original = getattr(target, name)

                def cancel_after(*args, **kwargs):
                    nonlocal cancelled
                    result = original(*args, **kwargs)
                    cancelled = True
                    return result

                with patch.object(target, name, side_effect=cancel_after) as operation:
                    with self.assertRaises(asyncio.CancelledError):
                        self.engine.refresh(sid, check_cancelled=check_cancelled)
                    if stage == "parse":
                        operation.assert_called_once()
                self.assertEqual(self._stored_state(), before)
                # 同一订阅可以继续刷新，证明取消释放了单飞门与写事务。
                self.assertNotIn("error", self.engine.refresh(sid))

    def test_batch_failure_rolls_back_entries_media_reopens_and_refresh_marker(self):
        sid = self._subscription()
        key = "tmdb:105556:tv:S01E001"
        blocker = rss_repo.add_rss_entry_with_media(sid, "blocker", "blocker", media_key=key)["id"]
        self.assertTrue(rss_repo.claim_rss_entry(blocker))
        entry = self.entries[0]
        entry.torrent_url = "magnet:?xt=urn:btih:" + "a" * 40
        payload = json.dumps({name: getattr(entry, name) for name in (
            "link", "torrent_url", "content_type", "episode", "release_group", "resolution", "series_title",
        )}, ensure_ascii=False)
        reopened = rss_repo.add_rss_entry_with_media(
            sid, entry.title, entry.guid, media_key=key, tmdb_id="105556", season=1, episode=1, payload=payload,
        )
        self.assertEqual(reopened["status"], "skipped")
        rss_repo.record_rss_entry_failure(blocker, "torrent_invalid", False)
        self.engine.parser.parse = Mock(return_value=[
            self.entries[0], RSSEntry(title="plain entry", guid="plain"), self.entries[1],
        ])
        before = self._stored_state()
        for trigger in (
            "BEFORE INSERT ON rss_entry_media WHEN NEW.episode=2",
            "AFTER UPDATE OF last_refreshed_at ON rss_items",
        ):
            with self.subTest(trigger=trigger):
                with db.get_conn() as conn:
                    conn.execute(
                        f"CREATE TRIGGER c03_reject_write {trigger} "
                        "BEGIN SELECT RAISE(ABORT, 'C03 injected write failure'); END"
                    )
                try:
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "C03 injected write failure"):
                        self.engine.refresh(sid)
                    self.assertEqual(self._stored_state(), before)
                finally:
                    with db.get_conn() as conn:
                        conn.execute("DROP TRIGGER c03_reject_write")

        # 失败释放单飞门；成功重跑仍遵守 guid 去重和自动语义重开规则。
        result = self.engine.refresh(sid)
        self.assertEqual(result["new"], 2)
        self.assertEqual(result["library_skipped"], 1)
        self.assertEqual(assert_present(rss_repo.get_rss_entry(reopened["id"]))["status"], "pending")

    def test_stable_refresh_publishes_entries_and_timestamp_together(self):
        sid = self._subscription()
        self.engine.parser.parse = Mock(return_value=[*self.entries, self.entries[0]])
        before = self._stored_state()
        update = rss_repo.update_rss_subscription

        def observe_before_marker(*args, **kwargs):
            # 外部连接在本批次更新刷新标记前不能读到任何半批条目。
            self.assertEqual(self._stored_state(), before)
            return update(*args, **kwargs)

        with patch("app.repositories.rss.update_rss_subscription", side_effect=observe_before_marker), patch(
            "app.database.now", return_value="2000-01-02 00:00:00",
        ):
            result = self.engine.refresh(sid)
        self.assertEqual(result, {
            "total": 3, "new": 2, "skipped": 1, "library_skipped": 1,
            "semantic_duplicates": 0, "identity_unresolved": 0,
            "library_check": {"sources": 1, "ready": 1, "unavailable": 0, "truncated": 0},
        })
        state = self._stored_state()
        self.assertEqual([row["status"] for row in state["rss_entries"]], ["pending", "skipped"])
        self.assertEqual(len(state["rss_entry_media"]), 2)
        self.assertEqual(state["rss_items"][0]["last_refreshed_at"], "2000-01-02 00:00:00")
        self.assertEqual(self.engine.refresh(sid)["new"], 0)


class RSSRefreshGateTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM rss_entries")
            conn.execute("DELETE FROM rss_items")

    @staticmethod
    def _subscription(suffix: str) -> int:
        return rss_repo.add_rss_subscription(
            f"subscription-{suffix}",
            f"https://example.invalid/{suffix}",
        )

    def test_same_subscription_second_refresh_returns_busy_without_waiting(self):
        sid = self._subscription("same")
        started = threading.Event()
        release = threading.Event()
        first_result: dict[str, dict] = {}
        first = RSSEngine()
        second = RSSEngine()

        def blocking_parse(_url):
            started.set()
            self.assertTrue(release.wait(2))
            return []

        first.parser.parse = Mock(side_effect=blocking_parse)
        second.parser.parse = Mock(return_value=[])
        thread = threading.Thread(
            target=lambda: first_result.setdefault("value", first.refresh(sid)),
        )
        thread.start()
        self.assertTrue(started.wait(1))
        try:
            self.assertEqual(second.refresh(sid), {
                "error": RSS_REFRESH_BUSY_ERROR,
                "busy": True,
            })
            second.parser.parse.assert_not_called()
        finally:
            release.set()
            thread.join(2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(first_result["value"], {"total": 0, "new": 0, "skipped": 0})

    def test_different_subscriptions_can_refresh_in_parallel(self):
        first_sid = self._subscription("first")
        second_sid = self._subscription("second")
        started = threading.Event()
        release = threading.Event()
        first = RSSEngine()
        second = RSSEngine()
        first.parser.parse = Mock(side_effect=lambda _url: (started.set(), release.wait(2), [])[2])
        second.parser.parse = Mock(return_value=[])
        thread = threading.Thread(target=lambda: first.refresh(first_sid))
        thread.start()
        self.assertTrue(started.wait(1))
        try:
            self.assertEqual(second.refresh(second_sid), {"total": 0, "new": 0, "skipped": 0})
            second.parser.parse.assert_called_once()
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_revision_is_rechecked_after_gate_acquisition(self):
        sid = self._subscription("revision")
        expected = rss_subscription_refresh_revision(rss_repo.get_rss_subscription(sid))
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[])

        def acquire_after_change(_sub_id):
            rss_repo.update_rss_subscription(sid, {
                "urls": "https://changed.invalid/revision",
            })
            return True

        with patch("app.modules.rss._try_acquire_rss_refresh", side_effect=acquire_after_change):
            result = engine.refresh(sid, expected_revision=expected)

        self.assertEqual(result, {
            "error": RSS_REFRESH_CONFLICT_ERROR,
            "conflict": True,
        })
        engine.parser.parse.assert_not_called()

    def test_gate_is_released_after_refresh_exception(self):
        sid = self._subscription("exception")
        failed = RSSEngine()
        failed.parser.parse = Mock(side_effect=RuntimeError("upstream secret"))
        with self.assertRaises(RuntimeError):
            failed.refresh(sid)

        recovered = RSSEngine()
        recovered.parser.parse = Mock(return_value=[])
        self.assertEqual(recovered.refresh(sid), {"total": 0, "new": 0, "skipped": 0})
        recovered.parser.parse.assert_called_once()

    def test_replacing_one_feed_preserves_other_backlog_and_rechecks_source_at_claim(self):
        first, second, third = [f"https://example.invalid/{name}" for name in ("a", "b", "c")]
        sid = rss_repo.add_rss_subscription("Mixed", first + "\n" + second, action="download")
        engine = RSSEngine()
        self.addCleanup(engine.close)
        engine.parser.parse = Mock(side_effect=lambda url: [RSSEntry(
            title=f"Release {url[-1]}", guid="shared", link=f"https://example.invalid/entry/{url[-1]}",
        )])
        self.assertEqual(engine.refresh(sid)["new"], 2)
        a, b = rss_repo.list_rss_entries(sid, order="received_asc").items
        rss_repo.update_rss_subscription(sid, {"urls": second + "\n" + first, "name": "Renamed"})
        self.assertEqual(rss_repo.list_rss_entries(sid, status="pending").total, 2)
        rss_repo.update_rss_subscription(sid, {"urls": second + "\n" + third})
        self.assertEqual([r["id"] for r in rss_repo.list_rss_entries(sid, status="pending").items], [b["id"]])
        rss_repo.update_rss_entries_processed([a["id"]], False)
        # 留在队列可手动选择，自动下载不能使用已移除的地址。
        engine.parser.parse = Mock(return_value=[])
        with patch.object(engine, "download_many", return_value={"success_count": 1}) as submit:
            self.assertEqual(engine.auto_download(sid)["downloaded"], 1)
        self.assertEqual(submit.call_args.args[0], [b["id"]])
        self.assertFalse(rss_repo.claim_rss_entry(a["id"], auto_guard=submit.call_args.kwargs["auto_guard"]))

    def test_auto_download_consumes_all_pending_entries_in_bounded_batches(self):
        engine = RSSEngine()
        engine.refresh = Mock(return_value={"total": 25, "new": 25, "skipped": 0})
        engine.download_many = Mock(side_effect=lambda ids, **kwargs: {
            "total": len(ids),
            "succeeded": [{"id": item} for item in ids],
            "existing": [],
            "unverified": [],
            "failed": [],
            "success_count": len(ids),
            "existing_count": 0,
            "unverified_count": 0,
            "failure_count": 0,
            "outcome_unknown_count": 0,
            "review_required": False,
        })
        sid = self._subscription("batch-25")
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        with db.get_conn() as conn:
            for i in range(25):
                rss_repo.add_rss_entry_with_media(sid, f"Episode {i}", str(i), connection=conn)
        result = engine.auto_download(sid)

        ids = [row["id"] for row in rss_repo.list_rss_entries(sid, order="received_desc").items]
        self.assertEqual(
            [call.args[0] for call in engine.download_many.call_args_list],
            [ids[:20], ids[20:]],
        )
        self.assertEqual(result["downloaded"], 25)
        self.assertEqual(result["failed"], 0)

    def test_auto_download_defers_backlog_beyond_one_round_budget(self):
        engine = RSSEngine()
        engine.refresh = Mock(return_value={"total": 105, "new": 105, "skipped": 0})
        engine.download_many = Mock(side_effect=lambda ids, **kwargs: {
            "total": len(ids), "succeeded": list(ids), "existing": [],
            "unverified": [], "failed": [], "success_count": len(ids),
            "existing_count": 0, "unverified_count": 0, "failure_count": 0,
            "outcome_unknown_count": 0, "review_required": False,
        })
        sid = self._subscription("batch-105")
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        with db.get_conn() as conn:
            for i in range(105):
                rss_repo.add_rss_entry_with_media(sid, f"Episode {i}", str(i), connection=conn)
        result = engine.auto_download(sid)

        self.assertEqual(result["downloaded"], 100)
        self.assertEqual(result["deferred"], 5)
        self.assertEqual(engine.download_many.call_count, 5)

    def test_all_failed_sources_do_not_advance_last_refresh_time(self):
        sid = self._subscription("all-failed")
        rss_repo.update_rss_subscription(sid, {
            "urls": "https://example.invalid/a\nhttps://example.invalid/b",
        })
        engine = RSSEngine()

        def failed_parse(_url):
            engine.parser.last_error_code = "fetch_failed"
            return []

        engine.parser.parse = Mock(side_effect=failed_parse)
        result = engine.refresh(sid)

        self.assertEqual(result["error_code"], "all_sources_failed")
        self.assertEqual(result["failed_sources"], 2)
        get_rss_subscription_result = rss_repo.get_rss_subscription(sid)
        assert get_rss_subscription_result is not None
        self.assertIsNone(get_rss_subscription_result["last_refreshed_at"])

    def test_valid_empty_feed_advances_last_refresh_time(self):
        sid = self._subscription("valid-empty")
        engine = RSSEngine()

        def empty_parse(_url):
            engine.parser.last_error_code = ""
            return []

        engine.parser.parse = Mock(side_effect=empty_parse)
        self.assertEqual(engine.refresh(sid), {"total": 0, "new": 0, "skipped": 0})
        get_rss_subscription_result_2 = rss_repo.get_rss_subscription(sid)
        assert get_rss_subscription_result_2 is not None
        self.assertTrue(get_rss_subscription_result_2["last_refreshed_at"])

    def test_scheduler_bounds_concurrent_refresh_threads(self):
        rows = [
            {"id": index, "action": "subscribe"}
            for index in range(1, 8)
        ]
        started = []

        class FakeThread:
            def __init__(self, *, target, args, name, daemon):
                self.target = target
                self.args = args
                self.name = name
                self.daemon = daemon

            def start(self):
                started.append(self)

        scheduler = RSSScheduler()
        with patch("app.repositories.rss.list_due_rss_subscriptions", return_value=rows), \
                patch("app.modules.rss_scheduler.threading.Thread", FakeThread), \
                patch.object(scheduler, "_run_cleanup_if_due", return_value=0):
            self.assertEqual(scheduler.run_due(), 4)

        self.assertEqual(len(started), 4)
        self.assertEqual(scheduler._running_ids, {1, 2, 3, 4})

    def test_scheduler_runs_stale_submission_recovery_each_cycle(self):
        scheduler = RSSScheduler()
        with patch.object(scheduler, "_run_cleanup_if_due"), patch(
            "app.repositories.rss.recover_stale_submitting_rss_entries",
            return_value=0,
        ) as recover, patch(
            "app.repositories.rss.list_due_rss_subscriptions", return_value=[]
        ):
            self.assertEqual(scheduler.run_due(), 0)

        recover.assert_called_once_with(stale_minutes=15)

    def test_scheduler_stop_waits_for_active_refresh_workers(self):
        scheduler = RSSScheduler()
        release = threading.Event()
        worker = threading.Thread(target=release.wait, name="rss-refresh-test", daemon=True)
        scheduler._workers[1] = worker
        scheduler._running_ids.add(1)
        worker.start()

        self.assertFalse(scheduler.stop(timeout=0.01))
        release.set()
        worker.join(timeout=1)
        self.assertTrue(scheduler.stop(timeout=0.1))

    def test_scheduler_stop_closes_worker_admission_during_due_query(self):
        scheduler = RSSScheduler()
        entered = threading.Event()
        release = threading.Event()
        results = []

        def delayed_due_rows():
            entered.set()
            release.wait(timeout=2)
            return [{"id": 9, "action": "download"}]

        with patch.object(scheduler, "_run_cleanup_if_due", return_value=0), patch(
            "app.repositories.rss.recover_stale_submitting_rss_entries",
            return_value=0,
        ), patch(
            "app.repositories.rss.list_due_rss_subscriptions",
            side_effect=delayed_due_rows,
        ), patch.object(scheduler, "_execute") as execute:
            runner = threading.Thread(target=lambda: results.append(scheduler.run_due()))
            runner.start()
            self.assertTrue(entered.wait(timeout=1))
            self.assertTrue(scheduler.stop(timeout=0.01))
            release.set()
            runner.join(timeout=1)

        self.assertFalse(runner.is_alive())
        self.assertEqual(results, [0])
        execute.assert_not_called()
        self.assertEqual(scheduler._running_ids, set())
        self.assertEqual(scheduler._workers, {})

    def test_scheduler_cancels_queued_refresh_when_subscription_is_paused(self):
        sid = rss_repo.add_rss_subscription(
            "queued-pause",
            "https://example.invalid/queued-pause",
            refresh_interval_minutes=10,
        )
        queued = []

        class FakeThread:
            def __init__(self, *, target, args, name, daemon):
                self.target = target
                self.args = args

            def start(self):
                queued.append(self)

        scheduler = RSSScheduler()
        row = rss_repo.get_rss_subscription(sid)
        with patch(
            "app.repositories.rss.list_due_rss_subscriptions", return_value=[row]
        ), patch(
            "app.modules.rss_scheduler.threading.Thread", FakeThread
        ), patch.object(
            scheduler, "_run_cleanup_if_due", return_value=0
        ), patch(
            "app.repositories.rss.recover_stale_submitting_rss_entries", return_value=0
        ):
            self.assertEqual(scheduler.run_due(), 1)

        rss_repo.update_rss_subscription(sid, {"enabled": 0})
        with patch("app.modules.rss.MikanParser.parse") as parse:
            queued[0].target(*queued[0].args)

        parse.assert_not_called()
        self.assertNotIn(sid, scheduler._running_ids)

    def test_parser_logs_do_not_expose_private_feed_url_or_exception(self):
        private_url = "https://secret.invalid/rss?passkey=RSS_SECRET"
        with patch("app.modules.rss._fetch_rss_payload", side_effect=RuntimeError(
            "failed https://secret.invalid/rss?passkey=RSS_SECRET"
        )), self.assertLogs("app.modules.rss", level="ERROR") as captured:
            self.assertEqual(MikanParser().parse(private_url), [])

        serialized = "\n".join(captured.output)
        self.assertIn("RSS 拉取失败", serialized)
        for secret in ("secret.invalid", "passkey", "RSS_SECRET"):
            self.assertNotIn(secret, serialized)

    def test_parser_uses_bounded_http_timeouts(self):
        observed: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["url"] = str(request.url)
            observed["host"] = request.headers.get("Host")
            observed["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(
                200,
                headers={"content-type": "application/rss+xml"},
                content=b"<rss><channel></channel></rss>",
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        source_url = "https://example.invalid/feed"
        parser = MikanParser()

        with patch(
            "app.modules.rss.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ), patch("app.modules.rss.httpx.Client", return_value=client) as client_factory:
            self.assertEqual(parser.parse(source_url), [])
        self.assertEqual(parser.last_error_code, "")

        options = client_factory.call_args.kwargs
        self.assertEqual(options["timeout"].connect, 10)
        self.assertEqual(options["timeout"].read, 30)
        self.assertFalse(options["follow_redirects"])
        self.assertFalse(options["trust_env"])
        self.assertEqual(options["headers"]["User-Agent"], MikanParser.USER_AGENT)
        self.assertEqual(observed["url"], "https://93.184.216.34/feed")
        self.assertEqual(observed["host"], "example.invalid")
        self.assertEqual(observed["sni"], "example.invalid")

    def test_source_validation_rejects_http_private_hosts_credentials_and_oversized_lists(self):
        rejected = (
            "http://example.com/feed",
            "https://127.0.0.1/feed",
            "https://user:secret@example.com/feed",
            "https://example.com/feed#private",
            "https://example.com:8443/feed",
        )
        for url in rejected:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_rss_source_url(url)

        with self.assertRaisesRegex(ValueError, "最多配置 20"):
            validate_rss_source_urls("\n".join(
                f"https://example.com/feed/{index}" for index in range(21)
            ))

    def test_parser_revalidates_redirect_target_before_following(self):
        requests_seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append(str(request.url))
            return httpx.Response(
                302,
                headers={"Location": "https://127.0.0.1/private-feed"},
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        source_url = "https://example.invalid/feed"

        with patch(
            "app.modules.rss.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ), patch("app.modules.rss.httpx.Client", return_value=client):
            parser = MikanParser()
            self.assertEqual(parser.parse(source_url), [])

        self.assertEqual(parser.last_error_code, "fetch_failed")
        self.assertEqual(requests_seen, ["https://93.184.216.34/feed"])

    def test_auto_download_preserves_unknown_outcome_summary(self):
        sid = self._subscription("auto-unknown")
        rss_repo.update_rss_subscription(sid, {"action": "download"})
        rss_repo.add_rss_entry_with_media(sid, "普通资源", "unknown")
        engine = RSSEngine()
        with patch.object(
            engine, "refresh", return_value={"total": 1, "new": 1, "skipped": 0},
        ), patch.object(
            engine,
            "download_many",
            return_value={
                "success_count": 0,
                "existing_count": 0,
                "unverified_count": 0,
                "failure_count": 1,
                "outcome_unknown_count": 1,
                "review_required": True,
            },
        ):
            result = engine.auto_download(sid)

        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["outcome_unknown_count"], 1)
        self.assertTrue(result["review_required"])

    def test_auto_download_applies_current_exclude_keywords_to_existing_pending_rows(self):
        sid = self._subscription("historical-filter")
        rss_repo.update_rss_subscription(sid, {"exclude_keywords": "合集", "action": "download"})
        # 历史普通条目可能没有 rss_entry_media；过滤时也必须补写可解释原因。
        excluded_id = rss_repo.add_rss_entry_with_media(
            sid,
            "作品 合集 01-12",
            "excluded-guid",
        )["id"]
        accepted_id = rss_repo.add_rss_entry_with_media(
            sid,
            "作品 S01E13",
            "accepted-guid",
        )["id"]
        engine = RSSEngine()
        with patch.object(
            engine, "refresh", return_value={"total": 2, "new": 0, "skipped": 0}
        ), patch.object(
            engine,
            "download_many",
            return_value={
                "success_count": 1,
                "existing_count": 0,
                "unverified_count": 0,
                "failure_count": 0,
                "outcome_unknown_count": 0,
                "review_required": False,
            },
        ) as download_many:
            result = engine.auto_download(sid)

        self.assertEqual(result["filtered"], 1)
        download_many.assert_called_once_with([accepted_id], auto_guard=ANY)
        self.assertTrue(download_many.call_args.kwargs["auto_guard"]())
        excluded = rss_repo.get_rss_entry(int(excluded_id))
        assert excluded is not None
        self.assertEqual(excluded["status"], "skipped")
        self.assertTrue(excluded["processed"])
        with db.get_conn() as conn:
            media = conn.execute(
                "SELECT skip_reason FROM rss_entry_media WHERE rss_entry_id=?",
                (int(excluded_id),),
            ).fetchone()
        self.assertEqual(media["skip_reason"], "命中当前订阅排除关键词")

    def test_partial_feed_and_unknown_download_are_reported_independently(self):
        sid = rss_repo.add_rss_subscription(
            "双源", "https://example.invalid/a\nhttps://example.invalid/b",
            action="download", refresh_interval_minutes=5,
        )
        entry_id = int(rss_repo.add_rss_entry_with_media(sid, "新一集", "rss-both")["id"])
        engine = RSSEngine()

        def parse(url):
            engine.parser.last_error_code = "fetch_failed" if url.endswith("/b") else ""
            return []

        def submit(ids, **_kwargs):
            self.assertEqual(ids, [entry_id])
            rss_repo.record_rss_entry_failure(entry_id, "qb_outcome_unknown", False)
            return {"total": 1, "failed": [{"id": entry_id, "error": "下载结果待核对"}],
                    "failure_count": 1, "outcome_unknown_count": 1}

        with patch("app.modules.rss_scheduler.RSSEngine", return_value=engine), patch.object(
            engine.parser, "parse", side_effect=parse,
        ), patch.object(engine, "download_many", side_effect=submit) as download, patch(
            "app.modules.telegram_notification_center.publish_notification_event", return_value=True,
        ) as publish:
            RSSScheduler()._execute(sid, "download")
            messages = [render_event(call.args[1]) for call in publish.call_args_list]
            self.assertTrue(any("请勿重复提交" in text for text in messages), messages)
            self.assertTrue(any("部分订阅源刷新失败" in text for text in messages), messages)
            rss_repo.update_rss_subscription(sid, {"last_refreshed_at": "2000-01-01 00:00:00"})
            RSSScheduler()._execute(sid, "download")
            download.assert_called_once()
            self.assertEqual(publish.call_count, 2)
        with db.get_conn() as conn:
            rss_repo.clear_rss_alert(conn, sid, feed=True)
        self.assertFalse(db.kv_get(rss_repo.rss_alert_key(sid, feed=True), ""))
        self.assertIn("outcome_unknown", db.kv_get(rss_repo.rss_alert_key(sid)))

    def test_scheduler_deduplicates_identical_alerts_until_recovery(self):
        sid = self._subscription("scheduler-alert")
        scheduler = RSSScheduler()
        issue = {
            "refresh": {"total": 1, "new": 1, "skipped": 0},
            "downloaded": 0,
            "existing": 0,
            "unverified": 0,
            "failed": 1,
            "outcome_unknown_count": 1,
            "review_required": True,
        }
        healthy = {"total": 0, "new": 0, "skipped": 0}
        with patch("app.modules.rss_scheduler.RSSEngine") as engine, patch(
            "app.modules.telegram_notification_center.publish_notification_event",
            return_value=True,
        ) as publisher:
            engine.return_value.auto_download.return_value = issue
            scheduler._execute(sid, "download")
            scheduler._execute(sid, "download")
            scheduler._execute(sid, "download")
            self.assertEqual(publisher.call_count, 1)
            engine.return_value.refresh.return_value = healthy
            scheduler._execute(sid, "subscribe")
            engine.return_value.auto_download.return_value = issue
            scheduler._execute(sid, "download")

        self.assertEqual(publisher.call_count, 2)
        event = publisher.call_args.args[1]
        rendered = render_event(event)
        self.assertEqual(event.layout, "relaxed")
        self.assertIn("- <b>📡 订阅：</b>", rendered)
        self.assertIn("\n\n- <b>📌 状态：</b>", rendered)

    def test_scheduler_retries_unresolved_alert_and_persists_delivery_signature(self):
        sid = self._subscription("scheduler-durable-alert")
        entry_id = rss_repo.add_rss_entry_with_media(sid, "待核对资源", "durable-alert-guid")["id"]
        assert (entry_id) is not None
        rss_repo.record_rss_entry_failure(int(entry_id), "qb_outcome_unknown", False)
        issue = {
            "refresh": {"total": 1, "new": 1, "skipped": 0},
            "downloaded": 0,
            "existing": 0,
            "unverified": 0,
            "failed": 1,
            "outcome_unknown_count": 1,
            "review_required": True,
            "failure_details": [{"id": int(entry_id), "error": "提交结果待核对"}],
        }
        healthy = {"total": 0, "new": 0, "skipped": 0}
        scheduler = RSSScheduler()
        with patch("app.modules.rss_scheduler.RSSEngine") as engine, patch(
            "app.modules.telegram_notification_center.publish_notification_event",
            return_value=True,
        ) as publisher:
            engine.return_value.auto_download.return_value = issue
            scheduler._execute(sid, "download")
            engine.return_value.refresh.return_value = healthy
            scheduler._execute(sid, "subscribe")

        self.assertEqual(publisher.call_count, 1)
        persisted = db.kv_get(rss_repo.rss_alert_key(sid), "")
        self.assertIn("outcome_unknown", persisted)

        restarted = RSSScheduler()
        with patch("app.modules.rss_scheduler.RSSEngine") as engine, patch(
            "app.modules.telegram_notification_center.publish_notification_event"
        ) as publisher:
            engine.return_value.refresh.return_value = healthy
            restarted._execute(sid, "subscribe")
        publisher.assert_not_called()

        rss_repo.update_rss_entries_processed([int(entry_id)], True)
        with patch("app.modules.rss_scheduler.RSSEngine") as engine:
            engine.return_value.refresh.return_value = healthy
            restarted._execute(sid, "subscribe")
        self.assertEqual(db.kv_get(rss_repo.rss_alert_key(sid), "missing"), "")

    def test_exhausted_retry_alert_survives_empty_refresh_and_scheduler_restart(self):
        sid = self._subscription("scheduler-exhausted")
        eid = int(rss_repo.add_rss_entry_with_media(sid, "耗尽重试", "exhausted")["id"])
        rss_repo.record_rss_entry_failure(eid, "qb_unavailable", True)
        with db.get_conn() as conn:
            conn.execute("UPDATE rss_entries SET retry_count=5 WHERE id=?", (eid,))
        scheduler = RSSScheduler()
        with patch("app.modules.rss_scheduler.RSSEngine") as engine, patch(
            "app.modules.telegram_notification_center.publish_notification_event", return_value=True,
        ) as publisher:
            engine.return_value.auto_download.return_value = {
                "failed": 1, "failure_details": [{"id": eid, "error": "qBittorrent 暂不可用"}],
            }
            engine.return_value.refresh.return_value = {"total": 0, "new": 0}
            scheduler._execute(sid, "download")
            before = db.kv_get(rss_repo.rss_alert_key(sid), "")
            self.assertIn("partial_failure", before)
            for instance in (scheduler, RSSScheduler()):
                instance._execute(sid, "subscribe")
                self.assertEqual(db.kv_get(rss_repo.rss_alert_key(sid), ""), before)
            publisher.assert_called_once()
            rss_repo.update_rss_entries_processed([eid], True)
            scheduler._execute(sid, "subscribe")
            self.assertEqual(db.kv_get(rss_repo.rss_alert_key(sid), "missing"), "")

    def test_recovery_clears_old_persisted_signature_after_new_alert_delivery_fails(self):
        scheduler = RSSScheduler()
        db.kv_set(
            rss_repo.rss_alert_key(9),
            json.dumps(["old_issue", "旧错误"], ensure_ascii=False),
        )
        with patch(
            "app.repositories.rss.get_rss_subscription",
            return_value={"name": "测试订阅"},
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_event",
            return_value=False,
        ):
            scheduler._notify_issue(9, "new_issue", [("错误", "新错误")])

        scheduler._clear_issue(9)

        self.assertEqual(db.kv_get(rss_repo.rss_alert_key(9), "missing"), "")

    def test_scheduler_warns_when_auto_download_outcome_is_unknown(self):
        scheduler = RSSScheduler()
        with patch("app.modules.rss_scheduler.RSSEngine") as engine:
            engine.return_value.auto_download.return_value = {
                "refresh": {"total": 1, "new": 1, "skipped": 0},
                "downloaded": 0,
                "existing": 0,
                "unverified": 0,
                "failed": 1,
                "outcome_unknown_count": 1,
                "review_required": True,
            }
            with self.assertLogs(
                "app.modules.rss_scheduler", level="WARNING"
            ) as captured:
                scheduler._execute(7, "download")

        output = "\n".join(captured.output)
        self.assertIn("结果待核对", output)
        self.assertIn("outcome_unknown=1", output)

    def test_scheduler_treats_busy_as_skip(self):
        scheduler = RSSScheduler()
        with patch("app.modules.rss_scheduler.RSSEngine") as engine:
            engine.return_value.refresh.return_value = {
                "error": RSS_REFRESH_BUSY_ERROR,
                "busy": True,
            }
            with self.assertLogs("app.modules.rss_scheduler", level="DEBUG") as captured:
                scheduler._execute(7, "subscribe")
        output = "\n".join(captured.output)
        self.assertIn("刷新跳过", output)
        self.assertNotIn("WARNING", output)


class RSSRefreshSurfaceTests(IsolatedDatabaseTestCase):
    class FakeBot:
        def __init__(self):
            self.message_handlers = []
            self.callback_handlers = []
            self.replies = []
            self.answers = []
            self.commands = []

        def message_handler(self, **filters):
            def decorate(handler):
                self.message_handlers.append((filters, handler))
                return handler
            return decorate

        def callback_query_handler(self, **filters):
            def decorate(handler):
                self.callback_handlers.append((filters, handler))
                return handler
            return decorate

        def reply_to(self, message, text, **kwargs):
            self.replies.append((message, text, kwargs))

        def answer_callback_query(self, *args, **kwargs):
            self.answers.append((args, kwargs))

        def set_my_commands(self, commands):
            self.commands = commands

    class AsyncFakeBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.messages = []
            self.edits = []
            self.actions = []

        def send_chat_action(self, chat_id, action):
            self.actions.append((chat_id, action))

        def send_message(self, chat_id, text, **kwargs):
            self.messages.append((chat_id, text, kwargs))
            return SimpleNamespace(message_id=31)

        def edit_message_text(self, text, chat_id, message_id, **kwargs):
            self.edits.append((chat_id, message_id, text, kwargs))

    class ImmediateThread:
        def __init__(self, *, target, args=(), name="", **_kwargs):
            self.target = target
            self.args = args
            self.name = name

        def start(self):
            if str(self.name).startswith("tg-progress-"):
                return
            self.target(*self.args)

    class FailingThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    @staticmethod
    def _telebot_types():
        class Markup:
            def __init__(self, row_width=2):
                self.row_width = row_width
                self.buttons = []

            def add(self, *buttons):
                self.buttons.extend(buttons)

        return SimpleNamespace(types=SimpleNamespace(
            InlineKeyboardMarkup=Markup,
            InlineKeyboardButton=lambda text, callback_data: SimpleNamespace(
                text=text, callback_data=callback_data,
            ),
            BotCommand=lambda command, description: SimpleNamespace(
                command=command, description=description,
            ),
        ))

    @staticmethod
    def _csrf(html: str) -> str:
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        if not match:
            match = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', html)
        if not match:
            raise AssertionError("CSRF token missing")
        return match.group(1)

    def test_web_refresh_and_auto_return_conflict_while_busy(self):
        with TestClient(create_app(start_background=False)) as client:
            page = client.get("/login")
            login = client.post("/login", data={
                "username": "admin",
                "password": "123456",
                "csrf_token": self._csrf(page.text),
            }, follow_redirects=False)
            self.assertEqual(login.status_code, 302)
            csrf = self._csrf(client.get("/settings").text)
            headers = {"X-CSRF-Token": csrf}
            busy = {"error": RSS_REFRESH_BUSY_ERROR, "busy": True}
            with patch("app.routes.rss_api.RSSEngine") as engine:
                engine.return_value.refresh.return_value = busy
                engine.return_value.auto_download.return_value = busy
                refresh = client.post("/api/rss/subscriptions/7/refresh", headers=headers)
                auto = client.post("/api/rss/subscriptions/7/auto", headers=headers)
        self.assertEqual(refresh.status_code, 409)
        self.assertTrue(refresh.json()["busy"])
        self.assertEqual(auto.status_code, 409)
        self.assertTrue(auto.json()["busy"])

    def test_web_pause_after_pending_snapshot_preserves_entry_for_next_auto_round(self):
        sid = rss_repo.add_rss_subscription(
            "Pause auto round", "https://feed.invalid/rss",
            exclude_keywords="合集", action="download", download_method="qb",
        )
        task_hash = "e" * 40
        entry_id = rss_repo.add_rss_entry_with_media(
            sid, "作品 合集", "paused-round:1",
            payload=json.dumps({"torrent_url": f"magnet:?xt=urn:btih:{task_hash}"}),
        )["id"]
        assert isinstance(entry_id, int)
        subscription_path = f"/api/rss/subscriptions/{sid}"
        auto_path = f"{subscription_path}/auto"
        loaded, resume_round = threading.Event(), threading.Event()
        list_entries = rss_repo.list_rss_entries

        def hold_after_pending_snapshot(*args, **kwargs):
            page = list_entries(*args, **kwargs)
            loaded.set()
            if not resume_round.wait(5):
                raise AssertionError("暂停配置未在自动轮次继续前保存")
            return page

        with (
            patch.dict("os.environ", {"QB_URL": "http://downloader.invalid"}),
            patch.object(MikanParser, "parse", return_value=[]),
            patch("app.modules.download_tracker.get_download_tracker"),
            patch("app.modules.download_dispatcher._submit_qb",
                  return_value={"ok": True, "task_id": task_hash}) as submit_qb,
            TestClient(create_app(start_background=False)) as client,
        ):
            login = client.post("/login", data={
                "username": "admin",
                "password": "123456",
                "csrf_token": self._csrf(client.get("/login").text),
            }, follow_redirects=False)
            self.assertEqual(login.status_code, 302)
            headers = {"X-CSRF-Token": self._csrf(client.get("/settings").text)}
            with (
                patch.object(rss_repo, "list_rss_entries", side_effect=hold_after_pending_snapshot),
                ThreadPoolExecutor(max_workers=1) as executor,
            ):
                worker = TestClient(client.app, cookies=client.cookies)
                try:
                    pending = executor.submit(worker.post, auto_path, headers=headers)
                    try:
                        self.assertTrue(loaded.wait(5), "自动轮次未读到 pending 快照")
                        paused = client.put(subscription_path, json={"enabled": False}, headers=headers)
                        self.assertEqual(paused.status_code, 200, paused.text)
                    finally:
                        resume_round.set()
                    stopped = pending.result(timeout=5)
                finally:
                    worker.close()

            row = assert_present(rss_repo.get_rss_entry(entry_id))
            with db.get_conn() as conn:
                skip = conn.execute(
                    "SELECT skip_reason FROM rss_entry_media WHERE rss_entry_id=?", (entry_id,)
                ).fetchone()
            self.assertEqual(
                (row["status"], row["processed"], row["download_request_id"], skip["skip_reason"] if skip else None),
                ("pending", 0, None, None),
                f"暂停后的自动轮次回执为 HTTP {stopped.status_code} {stopped.text}",
            )
            self.assertEqual(stopped.status_code, 400, stopped.text)
            self.assertTrue(stopped.json()["conflict"], stopped.text)
            submit_qb.assert_not_called()

            resumed = client.put(
                subscription_path, json={"enabled": True, "exclude_keywords": ""}, headers=headers,
            )
            self.assertEqual(resumed.status_code, 200, resumed.text)
            completed = client.post(auto_path, headers=headers)
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertEqual(completed.json()["result"]["downloaded"], 1, completed.text)
            submit_qb.assert_called_once()

        with db.get_conn() as conn:
            receipts = conn.execute(
                "SELECT e.status,e.processed,r.status AS request_status,r.qb_status "
                "FROM download_requests r LEFT JOIN rss_entries e ON e.download_request_id=r.id AND e.id=? "
                "WHERE r.origin=?",
                (entry_id, f"rss:{sid}"),
            ).fetchall()
        self.assertEqual([tuple(row) for row in receipts], [("downloaded", 1, "submitted", "submitted")])

    def test_web_auto_rechecks_edit_after_claim_before_dispatch(self):
        self._web_auto_edit_before_backend(False)

    def test_web_auto_rechecks_edit_after_download_target_claim(self):
        self._web_auto_edit_before_backend(True)

    def _web_auto_edit_before_backend(self, target_claimed):
        from app.indexers import downloads
        from app.repositories import download_requests

        task_hash = ("d" if target_claimed else "b") * 40
        item = RSSEntry(title="Episode", guid="edit-after-claim", torrent_url=f"magnet:?xt=urn:btih:{task_hash}")
        module, name = ((download_requests, "claim_download_request") if target_claimed
                        else (downloads, "prepare_download_input"))
        selected = getattr(module, name)
        with (
            patch.dict("os.environ", {"QB_URL": "http://downloader.invalid"}),
            patch.object(MikanParser, "parse", return_value=[item]),
            patch("app.modules.download_tracker.get_download_tracker"),
            patch("app.modules.download_dispatcher._submit_qb", return_value={"ok": True, "task_id": task_hash}) as submit_qb,
            TestClient(create_app(start_background=False)) as client,
        ):
            login = client.post("/login", data={
                "username": "admin", "password": "123456", "csrf_token": self._csrf(client.get("/login").text),
            }, follow_redirects=False)
            self.assertEqual(login.status_code, 302)
            headers = {"X-CSRF-Token": self._csrf(client.get("/settings").text)}
            created = client.post("/api/rss/subscriptions", headers=headers, json={
                "name": "Edit during automatic delivery", "urls": "https://edit.invalid/rss",
                "action": "download", "download_method": "qb", "qb_save_path": "/old",
            })
            self.assertEqual(created.status_code, 200, created.text)
            sid = created.json()["id"]
            path = f"/api/rss/subscriptions/{sid}"

            def edit_after_claim(*args, **kwargs):
                result = selected(*args, **kwargs)
                row = rss_repo.list_rss_entries(sub_id=sid).items[0]
                self.assertEqual(row["status"], "submitting")
                self.assertEqual(row["delivery_backend_status"], "submitting" if target_claimed else None)
                change = {"qb_save_path": "/new"} if target_claimed else {"enabled": False, "qb_save_path": "/new"}
                saved = client.put(path, headers=headers, json=change)
                self.assertEqual(saved.status_code, 200, saved.text)
                return result

            with patch.object(module, name, side_effect=edit_after_claim):
                stopped = client.post(f"{path}/auto", headers=headers)
            self.assertEqual(submit_qb.call_count, 0, (stopped.text, submit_qb.call_args))
            before_resume = rss_repo.list_rss_entries(sub_id=sid).items[0]
            self.assertEqual((before_resume["status"], before_resume["download_request_id"],
                              before_resume["download_request_key"]), ("pending", None, ""))
            if not target_claimed:
                self.assertEqual(client.post(f"{path}/auto", headers=headers).status_code, 400)
                self.assertEqual(client.put(path, headers=headers, json={"enabled": True}).status_code, 200)
            resumed = client.post(f"{path}/auto", headers=headers)
            self.assertEqual(resumed.status_code, 200, resumed.text)
            self.assertEqual(resumed.json()["result"]["downloaded"], 1, resumed.text)
            submit_qb.assert_called_once()
            self.assertEqual(submit_qb.call_args.kwargs["save_path"], "/new")
            self.assertEqual(client.post(f"{path}/auto", headers=headers).json()["result"]["downloaded"], 0)
            submit_qb.assert_called_once()

    def test_web_refresh_exception_is_sanitized(self):
        secret = "https://secret.invalid/rss?passkey=RSS_SECRET"
        with TestClient(create_app(start_background=False)) as client:
            page = client.get("/login")
            login = client.post("/login", data={
                "username": "admin",
                "password": "123456",
                "csrf_token": self._csrf(page.text),
            }, follow_redirects=False)
            self.assertEqual(login.status_code, 302)
            csrf = self._csrf(client.get("/settings").text)
            with patch("app.routes.rss_api.RSSEngine") as engine:
                engine.return_value.refresh.side_effect = RuntimeError(secret)
                response = client.post(
                    "/api/rss/subscriptions/7/refresh",
                    headers={"X-CSRF-Token": csrf},
                )
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(secret, response.text)
        self.assertNotIn("passkey", response.text.casefold())

    def test_telegram_rss_commands_without_ids_reply_with_actionable_choices(self):
        bot = self.FakeBot()
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch("app.repositories.rss.list_rss_subscriptions", return_value=[{
            "id": 1, "name": "mikanani", "enabled": 1,
        }]), patch("app.repositories.rss.list_rss_entries", return_value=SimpleNamespace(items=[{
            "id": 9, "title": "示例 RSS 条目",
        }], total=1)):
            handlers._register_commands(bot, self._telebot_types())
            refresh_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["rss_refresh"]
            )
            download_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["rss_dl"]
            )
            refresh_handler(SimpleNamespace(
                text="/rss_refresh", chat=SimpleNamespace(id=100), message_id=1,
            ))
            download_handler(SimpleNamespace(
                text="/rss_dl", chat=SimpleNamespace(id=100), message_id=2,
            ))

        self.assertIn("请选择要刷新的订阅", bot.replies[0][1])
        self.assertIn("/rss_refresh 1", bot.replies[0][1])
        self.assertIn("mikanani", bot.replies[0][1])
        self.assertIn("请选择要下载的条目", bot.replies[1][1])
        self.assertIn("/rss_dl 9", bot.replies[1][1])
        self.assertIn("示例 RSS 条目", bot.replies[1][1])

    def test_telegram_rss_command_fallback_matches_bot_suffix(self):
        bot = self.FakeBot()
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch("app.repositories.rss.list_rss_subscriptions", return_value=[]):
            handlers._register_commands(bot, self._telebot_types())
            fallback_filter, fallback_handler = next(
                (filters, handler) for filters, handler in bot.message_handlers
                if filters.get("content_types") == ["text"]
                and callable(filters.get("func"))
                and filters["func"](SimpleNamespace(text="/rss_refresh@MediaFluxBot"))
            )
            self.assertTrue(fallback_filter["func"](
                SimpleNamespace(text="/rss_refresh@MediaFluxBot")
            ))
            fallback_handler(SimpleNamespace(
                text="/rss_refresh@MediaFluxBot",
                chat=SimpleNamespace(id=100),
                message_id=3,
            ))

        self.assertIn("暂无 RSS 订阅", bot.replies[-1][1])

    def test_telegram_rss_commands_require_confirmation_then_finish_in_place(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        subscription = {
            "id": 7,
            "name": "mikanani",
            "enabled": 1,
            "updated_at": "2026-08-09 12:00:00",
            "urls": "https://example.invalid/rss",
            "parser": "mikan",
            "exclude_keywords": "",
            "action": "subscribe",
        }
        expected_revision = rss_subscription_refresh_revision(subscription)
        entry = {"id": 9, "title": "示例 RSS 条目", "status": "pending"}
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch("app.bot.handlers.threading.Thread", self.ImmediateThread), patch(
            "app.repositories.rss.get_rss_subscription", return_value=subscription,
        ), patch("app.repositories.rss.get_rss_entry", return_value=entry), patch(
            "app.modules.rss.RSSEngine.refresh",
            return_value={"total": 8, "new": 3, "skipped": 5},
        ) as refresh, patch(
            "app.modules.rss_delivery.prepare",
            return_value=({"status": "confirmation_required", "data": {"target": "qbittorrent"}}, "frozen"),
        ) as prepare, patch(
            "app.modules.rss_delivery.execute",
            return_value={"status": "completed", "data": {"submitted": 1, "target": "qbittorrent"}},
        ) as download:
            handlers._register_commands(bot, telebot)
            refresh_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["rss_refresh"]
            )
            download_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["rss_dl"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            refresh_handler(SimpleNamespace(
                text="/rss_refresh 7",
                chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9),
                message_id=1,
            ))
            self.assertIn("确认刷新 RSS 订阅", bot.replies[0][1])
            refresh.assert_not_called()
            refresh_callback = bot.replies[0][2]["reply_markup"].buttons[0].callback_data
            confirmation_handler(SimpleNamespace(
                id="refresh-confirm",
                data=refresh_callback,
                from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=11),
            ))

            download_handler(SimpleNamespace(
                text="/rss_dl 9",
                chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9),
                message_id=2,
            ))
            self.assertIn("确认提交 RSS 下载", bot.replies[1][1])
            download.assert_not_called()
            download_callback = bot.replies[1][2]["reply_markup"].buttons[0].callback_data
            confirmation_handler(SimpleNamespace(
                id="download-confirm",
                data=download_callback,
                from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=12),
            ))

        refresh.assert_called_once_with(7, expected_revision=expected_revision)
        prepare.assert_called_once_with("download", {"entry_ids": [9]})
        self.assertIn("目标：qBittorrent", bot.replies[1][1])
        download.assert_called_once_with("download", {"entry_ids": [9]}, expected_context="frozen")
        self.assertIn("正在刷新 RSS 订阅", bot.messages[0][1])
        edit_texts = [row[2] for row in bot.edits]
        self.assertTrue(any("RSS 刷新已确认" in text for text in edit_texts))
        self.assertTrue(any("RSS 刷新完成" in text for text in edit_texts))
        self.assertIn("正在提交 RSS 下载", bot.messages[1][1])
        self.assertTrue(any("RSS 下载已确认" in text for text in edit_texts))
        download_result = next(text for text in edit_texts if "RSS 下载已提交" in text)
        self.assertIn("qBittorrent", download_result)
        confirmation_edits = [row for row in bot.edits if "已确认" in row[2]]
        self.assertTrue(confirmation_edits)
        self.assertTrue(all(row[3].get("reply_markup") is None for row in confirmation_edits))

    def test_telegram_busy_reply_is_not_reported_as_failure(self):
        bot = self.FakeBot()
        msg = SimpleNamespace(text="/rss_refresh 7", chat=SimpleNamespace(id=100))
        with patch("app.modules.rss.RSSEngine.refresh", return_value={
            "error": RSS_REFRESH_BUSY_ERROR,
            "busy": True,
        }):
            handlers._run_rss_refresh(bot, msg, 7, None)
        self.assertEqual(bot.replies[-1][1], RSS_REFRESH_BUSY_ERROR)
        self.assertNotIn("刷新失败", bot.replies[-1][1])

    def test_telegram_partial_refresh_and_unknown_download_are_explicit(self):
        bot = self.FakeBot()
        msg = SimpleNamespace(text="/rss_refresh 7", chat=SimpleNamespace(id=100))
        with patch("app.modules.rss.RSSEngine.refresh", return_value={
            "total": 8, "new": 3, "skipped": 5,
            "partial": True, "failed_sources": 2,
        }):
            handlers._run_rss_refresh(bot, msg, 7, None)
        refresh_text = bot.replies[-1][1]
        self.assertIn("RSS 刷新部分完成", refresh_text)
        self.assertIn("暂不可用源：2", refresh_text)

        with patch("app.modules.rss_delivery.execute", return_value={
            "ok": False, "status": "review_required", "data": {"outcome_unknown": 1},
        }):
            handlers._run_rss_download(bot, msg, 9, None, "download", "frozen")
        download_text = bot.replies[-1][1]
        self.assertIn("RSS 下载结果待核对", download_text)
        self.assertIn("勿直接重复提交", download_text)
        self.assertNotIn("提交失败", download_text)

    def test_telegram_refresh_exception_is_sanitized(self):
        bot = self.FakeBot()
        msg = SimpleNamespace(text="/rss_refresh 7", chat=SimpleNamespace(id=100))
        with patch(
            "app.modules.rss.RSSEngine.refresh",
            side_effect=RuntimeError("https://secret.invalid/rss?passkey=RSS_SECRET"),
        ):
            handlers._run_rss_refresh(bot, msg, 7, None)
        self.assertEqual(bot.replies[-1][1], "刷新失败，请稍后重试")
        self.assertNotIn("passkey", bot.replies[-1][1].casefold())


    def test_unified_organize_command_selects_scope_and_starts_local_workflow(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        values = {"TG_CHAT_ID": "100", "GY_ORGANIZE_TARGET_DIR": "target-id"}
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": values.get(key, default),
        ), patch(
            "app.bot.handlers._maintenance_task_busy", return_value=False,
        ), patch(
            "app.bot.handlers._configured_organize_sources",
            return_value=[{"id": "source-id", "name": "动画"}],
        ), patch(
            "app.bot.handlers._configured_local_organize_sources",
            return_value=[SimpleNamespace(id=7, name="qB 下载")],
        ), patch(
            "app.bot.handlers._start_organize", return_value=True,
        ) as start_local:
            handlers._register_commands(bot, telebot)
            self.assertFalse(any(
                filters.get("commands") == ["organize_gy"]
                for filters, _handler in bot.message_handlers
            ))
            command = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["organize"]
            )
            confirmation = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            message = SimpleNamespace(
                text="/organize", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=4,
            )
            command(message)

            self.assertIn("选择整理范围", bot.replies[-1][1])
            buttons = bot.replies[-1][2]["reply_markup"].buttons
            self.assertEqual(
                [button.text for button in buttons],
                ["光鸭云盘", "本地下载", "全部整理", "取消"],
            )
            local_button = next(button for button in buttons if button.text == "本地下载")
            callback_message = SimpleNamespace(chat=SimpleNamespace(id=100), message_id=14)
            confirmation(SimpleNamespace(
                id="organize-local", data=local_button.callback_data,
                from_user=SimpleNamespace(id=9), message=callback_message,
            ))

        start_local.assert_called_once_with(bot, telebot, callback_message, "local", "9")
        self.assertTrue(any("本地下载整理已确认" in row[2] for row in bot.edits))

    def test_all_organize_runs_cloud_then_local_and_finishes_once(self):
        from app.modules.organize import OrganizeRules

        progress = Mock()
        order = []
        rules = OrganizeRules()
        cloud_state = {
            "status": "completed",
            "stats": {
                "moved": 0,
                "need_confirm": 1,
                "confirmation_groups": [{"identity": "待确认动画"}],
            },
        }
        local_summary = {
            "completed": 1, "requires_manual": 1, "failed": 0,
            "moved_items": 3, "source_errors": [],
            "task_ids": [7],
            "task_results": {7: {"status": "requires_manual", "preview": {}}},
        }
        progress.finish.side_effect = lambda _text: order.append("summary")
        with patch(
            "app.bot.handlers._run_guangya_organize_stage",
            side_effect=lambda *args, **kwargs: (order.append("cloud"), cloud_state)[1],
        ), patch(
            "app.bot.handlers._run_local_organize_stage",
            side_effect=lambda *args, **kwargs: (order.append("local"), local_summary)[1],
        ), patch(
            "app.bot.handlers.render_event", return_value="combined-result",
        ), patch(
            "app.modules.organize.OrganizeRules.from_config", return_value=rules,
        ), patch(
            "app.modules.organize.Organizer.notify_task_confirmations",
            side_effect=lambda *args, **kwargs: order.append("cloud-confirmations") or True,
        ) as notify_confirmations, patch(
            "app.bot.handlers._notify_local_organize_confirmations",
            side_effect=lambda *args, **kwargs: order.append("local-confirmations") or 1,
        ) as notify_local_confirmations, patch(
            "app.bot.handlers.send_event_result",
        ) as send:
            handlers._organize_running = True
            handlers._local_organize_running = True
            handlers._do_organize_all(
                100, [{"id": "source-id", "name": "动画"}], "target-id", progress,
            )

        self.assertEqual(order, [
            "cloud", "local", "summary",
            "cloud-confirmations", "local-confirmations",
        ])
        progress.finish.assert_called_once_with("combined-result")
        notify_confirmations.assert_called_once_with(
            cloud_state["stats"],
            rules,
            source_name="1 个源目录",
            chat_id="100",
        )
        notify_local_confirmations.assert_called_once_with(local_summary, "100")
        send.assert_not_called()
        self.assertFalse(handlers._organize_running)
        self.assertFalse(handlers._local_organize_running)

    def test_all_organize_marks_cloud_confirmation_as_attention(self):
        event = handlers._all_organize_event(
            {
                "status": "completed",
                "stats": {
                    "moved": 0,
                    "need_confirm": 1,
                    "failed": 0,
                },
            },
            {
                "completed": 5,
                "requires_manual": 0,
                "failed": 0,
                "moved_items": 5,
                "source_errors": [],
            },
        )

        self.assertEqual(event.title, "全部整理部分完成")
        self.assertEqual(dict(event.fields)["状态"], "需要处理")
        self.assertIn("若未收到", str(event.footer))
        self.assertIn("Web", str(event.footer))

    def test_local_organize_finishes_summary_then_sends_confirmation_cards(self):
        progress = Mock()
        order = []
        summary = {
            "completed": 0,
            "requires_manual": 1,
            "failed": 0,
            "moved_items": 0,
            "source_errors": [],
            "task_ids": [7],
            "task_results": {7: {"status": "requires_manual", "preview": {}}},
        }
        progress.finish.side_effect = lambda _text: order.append("summary")
        with patch(
            "app.bot.handlers._run_local_organize_stage", return_value=summary,
        ), patch(
            "app.bot.handlers.render_event", return_value="local-result",
        ), patch(
            "app.bot.handlers._notify_local_organize_confirmations",
            side_effect=lambda *args, **kwargs: order.append("confirmations") or 1,
        ) as notify_confirmations:
            handlers._local_organize_running = True
            handlers._do_organize_local("100", progress)

        self.assertEqual(order, ["summary", "confirmations"])
        progress.finish.assert_called_once_with("local-result")
        notify_confirmations.assert_called_once_with(summary, "100")
        self.assertFalse(handlers._local_organize_running)

    def test_local_confirmation_dispatch_uses_captured_preview_and_chat(self):
        result = {"status": "requires_manual", "preview": {"candidate": {"tmdb_id": "1"}}}
        task = SimpleNamespace(status="requires_manual")
        summary = {
            "task_ids": [7],
            "task_results": {7: result},
        }
        with patch(
            "app.repositories.local_media.get_local_media_task", return_value=task,
        ), patch(
            "app.modules.local_media_notifications.notify_local_media_task",
            return_value=True,
        ) as notify:
            delivered = handlers._notify_local_organize_confirmations(summary, "-100")

        self.assertEqual(delivered, 1)
        notify.assert_called_once_with(
            7, result, owner="admin", chat_id="-100",
        )

    def test_sync_command_requires_owner_bound_confirmation(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        values = {"TG_CHAT_ID": "100"}
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": values.get(key, default),
        ), patch(
            "app.bot.handlers._maintenance_task_busy", return_value=False
        ), patch(
            "app.bot.handlers._start_sync_gy", return_value=True
        ) as start_sync:
            handlers._register_commands(bot, telebot)
            sync_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["sync_gy"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            sync_message = SimpleNamespace(
                text="/sync_gy", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=1,
            )
            sync_handler(sync_message)
            start_sync.assert_not_called()
            self.assertIn("确认同步光鸭 STRM", bot.replies[0][1])

            callback_data = bot.replies[0][2]["reply_markup"].buttons[0].callback_data
            callback_message = SimpleNamespace(
                chat=SimpleNamespace(id=100), message_id=10,
            )
            confirmation_handler(SimpleNamespace(
                id="confirm-sync", data=callback_data,
                from_user=SimpleNamespace(id=9), message=callback_message,
            ))
            start_sync.assert_called_once_with(bot, telebot, callback_message)

            sealed = [row for row in bot.edits if "已确认" in row[2]]
            self.assertEqual(len(sealed), 1)
            self.assertTrue(all(row[3].get("reply_markup") is None for row in sealed))
            self.assertTrue(any("STRM 同步已确认" in row[2] for row in sealed))

    def test_sync_confirmation_cancel_never_starts_task(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch(
            "app.bot.handlers._maintenance_task_busy", return_value=False
        ), patch("app.bot.handlers._start_sync_gy") as start_sync:
            handlers._register_commands(bot, telebot)
            sync_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["sync_gy"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            sync_handler(SimpleNamespace(
                text="/sync_gy", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=1,
            ))
            cancel_data = bot.replies[0][2]["reply_markup"].buttons[1].callback_data
            confirmation_handler(SimpleNamespace(
                id="cancel", data=cancel_data, from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=11),
            ))

        start_sync.assert_not_called()
        self.assertEqual(bot.answers[-1][0][1], "操作已取消")
        self.assertIn("操作已取消", bot.edits[-1][2])

    def test_sync_confirmation_start_failure_closes_original_card(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch(
            "app.bot.handlers._maintenance_task_busy", return_value=False
        ), patch("app.bot.handlers._start_sync_gy", return_value=False):
            handlers._register_commands(bot, telebot)
            sync_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["sync_gy"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            sync_handler(SimpleNamespace(
                text="/sync_gy", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=1,
            ))
            callback_data = bot.replies[0][2]["reply_markup"].buttons[0].callback_data
            callback_message = SimpleNamespace(chat=SimpleNamespace(id=100), message_id=11)
            confirmation_handler(SimpleNamespace(
                id="confirm", data=callback_data, from_user=SimpleNamespace(id=9),
                message=callback_message,
            ))

        self.assertIn("STRM 同步未启动", bot.edits[-1][2])
        self.assertIsNone(bot.edits[-1][3].get("reply_markup"))

    def test_rss_thread_start_failure_finishes_progress_and_closes_confirmation(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        subscription = {
            "id": 7, "name": "mikanani", "enabled": 1,
            "updated_at": "2026-08-20 12:00:00",
        }
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch(
            "app.bot.handlers.threading.Thread", self.FailingThread
        ), patch("app.repositories.rss.get_rss_subscription", return_value=subscription):
            handlers._register_commands(bot, telebot)
            refresh_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["rss_refresh"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            refresh_handler(SimpleNamespace(
                text="/rss_refresh 7", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=1,
            ))
            callback_data = bot.replies[0][2]["reply_markup"].buttons[0].callback_data
            confirmation_handler(SimpleNamespace(
                id="confirm", data=callback_data, from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=11),
            ))

        edit_texts = [row[2] for row in bot.edits]
        self.assertTrue(any("操作未启动" in text for text in edit_texts))
        self.assertIn("操作未启动", edit_texts[-1])
        self.assertIsNone(bot.edits[-1][3].get("reply_markup"))

    def test_consumed_confirmation_replay_keeps_original_progress(self):
        from app.modules.telegram_write_confirmations import (
            reset_telegram_write_confirmation_store_for_tests,
        )

        reset_telegram_write_confirmation_store_for_tests()
        bot = self.AsyncFakeBot()
        telebot = self._telebot_types()
        with patch(
            "app.bot.handlers.get",
            side_effect=lambda key, default="": "100" if key == "TG_CHAT_ID" else default,
        ), patch(
            "app.bot.handlers._maintenance_task_busy", return_value=False
        ), patch("app.bot.handlers._start_sync_gy", return_value=True) as start_sync:
            handlers._register_commands(bot, telebot)
            sync_handler = next(
                handler for filters, handler in bot.message_handlers
                if filters.get("commands") == ["sync_gy"]
            )
            confirmation_handler = next(
                handler for filters, handler in bot.callback_handlers
                if filters["func"](SimpleNamespace(data="tgc:opaque"))
            )
            sync_handler(SimpleNamespace(
                text="/sync_gy", chat=SimpleNamespace(id=100),
                from_user=SimpleNamespace(id=9), message_id=1,
            ))
            callback_data = bot.replies[0][2]["reply_markup"].buttons[0].callback_data
            callback = SimpleNamespace(
                id="confirm", data=callback_data, from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=11),
            )
            confirmation_handler(callback)
            original_edits = list(bot.edits)
            confirmation_handler(callback)

        start_sync.assert_called_once()
        self.assertEqual(bot.edits, original_edits)
        self.assertIn("STRM 同步已确认", bot.edits[-1][2])
        self.assertIsNone(bot.edits[-1][3].get("reply_markup"))
        self.assertIn("已过期或已处理", bot.answers[-1][0][1])
        self.assertTrue(bot.answers[-1][1].get("show_alert"))

    def test_organize_start_rechecks_current_configuration_before_locking(self):
        bot = self.FakeBot()
        telebot = self._telebot_types()
        message = SimpleNamespace(chat=SimpleNamespace(id=100), message_id=1)
        fake_lock = Mock()
        with patch(
            "app.bot.handlers._configured_organize_sources", return_value=[]
        ), patch(
            "app.bot.handlers.get", return_value=""
        ), patch("app.bot.handlers._task_lock", fake_lock):
            self.assertFalse(handlers._start_organize(bot, telebot, message, "guangya", "9"))
        fake_lock.acquire.assert_not_called()
        self.assertIn("未配置整理源目录或目标目录", bot.replies[-1][1])
