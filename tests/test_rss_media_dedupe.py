from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.sax.saxutils import escape

from app import database as db
from app.repositories import rss as rss_repo
from app.clients.base import SeriesCandidate, SeriesEpisodeInventory, SeriesSearchResult
from app.modules.media_identity import build_media_key, parse_episode_label
from app.modules.rss import RSSEngine, RSSEntry, rss_subscription_refresh_revision
from app.modules.rss_subscription_config import (
    RSSSubscriptionConfigError,
    normalize_rss_subscription_create,
)
from app.modules.rss_subscriptions import apply_change
from app.services import inspect_series_episode_inventory_by_tmdb
from tests.support import IsolatedDatabaseTestCase, assert_present


class RSSMediaDedupeTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM rss_entry_media")
            conn.execute("DELETE FROM rss_entries")
            conn.execute("DELETE FROM rss_media_bindings")
            conn.execute("DELETE FROM rss_items")

    def refresh_feed(self, sid, title, *, positions=(), inventory=None, verified=True,
                     auto=False, infohash="a" * 40, present=True):
        source = "magnet:?xt=urn:btih:" + infohash
        item = '<item><title>' + escape(title) + '</title><guid>discovery</guid><link>' + source + '</link></item>'
        feed = (
            '<rss version="2.0"><channel><title>Bound</title>' + (item if present else '') + '</channel></rss>'
        ).encode()
        engine = RSSEngine()
        with (
            patch("app.modules.rss._fetch_rss_payload", return_value=(feed, {})),
            patch.object(engine, "_bound_tv_title_keys", return_value=({"bound"}, verified)),
            patch.object(engine, "_existing_library_episodes", return_value=(set(positions), inventory or {
                "sources": 1, "ready": 1, "unavailable": 0, "truncated": 0,
            })),
        ):
            result = engine.auto_download(sid) if auto else engine.refresh(sid)
        row = next(row for row in rss_repo.list_rss_entries(sub_id=sid).items if row["guid"] == "discovery")
        return result, row

    def historical_skip(self, sid, title, *, reason="媒体库已存在该剧集", episode=1):
        source = "magnet:?xt=urn:btih:" + "a" * 40
        return int(rss_repo.add_rss_entry_with_media(
            sid, title, "discovery", payload=json.dumps({
                "link": source, "torrent_url": source, "episode": f"S01E{episode:02d}",
                "series_title": "Bound", "content_type": "", "release_group": "", "resolution": "1080p",
            }, ensure_ascii=False),
            media_key=build_media_key("105556", "tv", 1, episode), tmdb_id="105556",
            season=1, episode=episode, skip_reason=reason,
        )["id"])

    def test_real_feed_preserves_default_specials_and_complete_episode_sets(self):
        cases = (
            ("Bound - 01 [1080p]", "E01", (2, 1)),
            ("Bound S00E01 1080p", "S00E01", (0, 1)),
            ("Bound S01E01-E02 1080p", "S01E01-E02", None),
            ("Bound S01E01E03 1080p", "S01E01,E03", None),
            ("Bound S01-S02 1080p", "S01-S02", None),
            ("Bound 01-03 1080p", "E01-E03", None),
        )
        for title, label, position in cases:
            with self.subTest(title=title):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
                    media_default_season=2, skip_existing_episodes=1,
                )
                result, row = self.refresh_feed(sid, title, positions={(1, 1), (1, 2)})
                self.assertEqual(row["status"], "pending")
                self.assertEqual(json.loads(row["payload"])["episode"], label)
                self.assertFalse(result.get("media_binding_bypassed"))
                self.assertEqual(row["media_key"], build_media_key("105556", "tv", *position) if position else "")
                with db.get_conn() as conn:
                    media = conn.execute("SELECT * FROM rss_entry_media WHERE rss_entry_id=?", (row["id"],)).fetchone()
                self.assertEqual(media["tmdb_id"], "105556")
                self.assertEqual((media["season"], media["episode"]), position or (None, None))

    def test_same_guid_refresh_reassesses_unconsumed_automatic_skips_and_is_idempotent(self):
        for title, old_episode, position in (
            ("Bound - 01 [1080p]", 1, (2, 1)),
            ("Bound S00E01 1080p", 1, (0, 1)),
            ("Bound S01E01-E02 1080p", 2, None),
        ):
            for reason in ("媒体库已存在该剧集", "相同 TMDB 剧集已在 RSS 队列或下载记录中"):
                with self.subTest(title=title, reason=reason):
                    sid = rss_repo.add_rss_subscription(
                        "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
                        media_default_season=2, skip_existing_episodes=1,
                    )
                    eid = self.historical_skip(sid, title, reason=reason, episode=old_episode)
                    before = dict(assert_present(rss_repo.get_rss_entry(eid)))
                    result, row = self.refresh_feed(sid, title, positions={(1, 1), (1, 2)})
                    self.assertEqual(result["new"], 0)
                    self.assertEqual((row["id"], row["status"], row["processed"]), (eid, "pending", 0))
                    self.assertEqual(row["created_at"], before["created_at"])
                    self.assertEqual(row["media_key"], build_media_key("105556", "tv", *position) if position else "")
                    self.assertEqual(row["skip_reason"], "")
                    self.assertNotEqual(json.loads(row["payload"])["episode"], f"S01E{old_episode:02d}")
                    _, again = self.refresh_feed(sid, title, positions={(1, 1), (1, 2)})
                    self.assertEqual(dict(again), dict(row))

    def test_current_inventory_and_new_media_key_blocker_still_skip_corrected_identity(self):
        for blocker in (False, True):
            with self.subTest(blocker=blocker):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
                    media_default_season=2, skip_existing_episodes=1,
                )
                eid = self.historical_skip(sid, "Bound - 01 [1080p]")
                if blocker:
                    owner = rss_repo.add_rss_entry_with_media(
                        sid, "owner", "owner", media_key=build_media_key("105556", "tv", 2, 1),
                    )["id"]
                    self.assertTrue(rss_repo.claim_rss_entry(owner))
                _, row = self.refresh_feed(sid, "Bound - 01 [1080p]", positions=() if blocker else {(2, 1)})
                self.assertEqual((row["id"], row["status"], row["processed"]), (eid, "skipped", 1))
                self.assertEqual(row["media_key"], build_media_key("105556", "tv", 2, 1))
                self.assertEqual(row["skip_reason"], "相同 TMDB 剧集已在 RSS 队列或下载记录中" if blocker else "媒体库已存在该剧集")

    def test_rebinding_reassesses_the_same_undelivered_guid_against_the_new_series(self):
        title = "Bound S01E01 1080p"
        for positions, inventory, expected, expected_id in (
            ((), None, "pending", "222"),
            ({(1, 1)}, None, "skipped", "222"),
            ((), {"sources": 1, "ready": 0, "unavailable": 1, "truncated": 0}, "skipped", "111"),
        ):
            with self.subTest(expected=expected, expected_id=expected_id):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="111", skip_existing_episodes=1,
                )
                _, first = self.refresh_feed(sid, title, positions={(1, 1)})
                self.assertEqual((first["status"], first["media_key"]), ("skipped", "tmdb:111:tv:S01E001"))
                rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "222"})
                stats, after = self.refresh_feed(sid, title, positions=positions, inventory=inventory)
                self.assertEqual((stats["new"], after["id"], after["status"]), (0, first["id"], expected))
                self.assertEqual(after["media_key"], build_media_key(expected_id, "tv", 1, 1))
                self.assertIsNone(after["download_request_id"])
                _, repeated = self.refresh_feed(sid, title, positions=positions, inventory=inventory)
                self.assertEqual(dict(repeated), dict(after))

    def test_untrusted_or_unavailable_refresh_does_not_reopen_old_library_skip(self):
        for verified, inventory in (
            (False, None),
            (True, {"sources": 1, "ready": 0, "unavailable": 1, "truncated": 0}),
            (True, {"sources": 1, "ready": 1, "unavailable": 0, "truncated": 1}),
        ):
            with self.subTest(verified=verified, inventory=inventory):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
                    media_default_season=2, skip_existing_episodes=1,
                )
                self.historical_skip(sid, "Bound - 01 [1080p]")
                before = dict(rss_repo.list_rss_entries(sub_id=sid).items[0])
                _, row = self.refresh_feed(sid, "Bound - 01 [1080p]", verified=verified, inventory=inventory)
                self.assertEqual(dict(row), before)

    def test_pending_rebind_refreshes_identity_before_auto_claim(self):
        for previous_tmdb_id, tmdb_id, available, episode in (
            ("111", "222", True, "S01E01"), ("111", "222", False, "S01E01"),
            ("111", "", False, "S01E01"), ("111", "", False, "S01E01-E02"),
            ("111", "222", False, "S01E01-E02"), ("", "222", False, "S01E01E03"),
        ):
            with self.subTest(previous_tmdb_id=previous_tmdb_id, tmdb_id=tmdb_id, in_library=available, episode=episode):
                title = f"Bound {episode} 1080p"
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", action="download", download_method="guangya",
                    media_tmdb_id=previous_tmdb_id, skip_existing_episodes=bool(previous_tmdb_id),
                )
                infohash = f"{sid:040x}"
                _, before = self.refresh_feed(sid, title, infohash=infohash)
                single_episode = episode == "S01E01"
                self.assertEqual((before["status"], before["media_tmdb_id"]), ("pending", previous_tmdb_id))
                self.assertEqual(before["media_key"], f"tmdb:{previous_tmdb_id}:tv:S01E001" if previous_tmdb_id and single_episode else "")
                edited = apply_change("update", {
                    "subscription_id": sid, "media_tmdb_id": tmdb_id, "skip_existing_episodes": bool(tmdb_id),
                })
                self.assertTrue(edited["ok"], edited)
                positions = {(1, 1)} if available else set()
                with patch("app.modules.download_dispatcher._submit_guangya", return_value={"ok": True, "task_id": "offline"}) as submit:
                    result, after = self.refresh_feed(sid, title, positions=positions, auto=True, infohash=infohash)
                    repeated, final = self.refresh_feed(sid, title, positions=positions, auto=True, infohash=infohash)
                    if tmdb_id and not available:
                        rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "333"})
                        _, preserved = self.refresh_feed(sid, title, positions={(1, 1)}, auto=True, infohash=infohash)
                        self.assertEqual(dict(preserved), dict(after))
                self.assertEqual((result["downloaded"], result["refresh"]["new"], result["refresh"].get("library_skipped", 0)),
                                 (int(not available), 0, int(available)))
                self.assertEqual((after["id"], after["media_tmdb_id"], after["media_key"], after["status"]),
                                 (before["id"], tmdb_id, f"tmdb:{tmdb_id}:tv:S01E001" if tmdb_id and single_episode else "",
                                  "skipped" if available else "downloaded"))
                self.assertEqual(after["download_request_id"] is None, available)
                self.assertEqual(repeated["downloaded"], 0)
                self.assertEqual(dict(final), dict(after))
                self.assertEqual(submit.call_count, int(not available))

    def test_restored_feed_submits_rediscovered_episode_but_keeps_manual_skip(self):
        restored = "https://restored.invalid/rss"
        other = "https://other.invalid/rss"
        urls = f"{restored}\n{other}"
        sid = rss_repo.add_rss_subscription(
            "Offline feeds", urls, action="download", download_method="guangya",
        )
        feed = (
            '<rss version="2.0"><channel><title>Bound</title>'
            + ''.join(
                f'<item><title>Bound S01E{episode:02d} 1080p</title><guid>episode-{episode}</guid>'
                f'<link>magnet:?xt=urn:btih:{episode:040x}</link></item>'
                for episode in (1, 2)
            )
            + '</channel></rss>'
        ).encode()

        def fetch(url, **_):
            if url == other:
                raise RuntimeError("fixture feed unavailable")
            return feed, {}

        engine = RSSEngine()
        self.addCleanup(engine.close)

        def episodes():
            return {row["guid"]: row for row in rss_repo.list_rss_entries(sub_id=sid).items}

        with (
            patch("app.modules.rss._fetch_rss_payload", side_effect=fetch),
            patch("app.modules.download_dispatcher._submit_guangya", return_value={
                "ok": True, "task_id": "offline-restored",
            }) as submit,
        ):
            self.assertEqual(engine.refresh(sid)["new"], 2)
            initial = {guid: row["id"] for guid, row in episodes().items()}
            self.assertEqual(rss_repo.update_rss_entries_processed([initial["episode-2"]], True), 1)
            rss_repo.update_rss_subscription(sid, {"urls": other})
            removed = episodes()["episode-1"]
            self.assertEqual((removed["status"], removed["skip_reason"]), ("skipped", "订阅来源已移除"))

            rss_repo.update_rss_subscription(sid, {"urls": urls})
            self.assertEqual(assert_present(rss_repo.get_rss_entry(removed["id"]))["status"], "skipped")
            result = engine.auto_download(sid)
            self.assertEqual((result["refresh"]["failed_sources"], result["downloaded"]), (1, 1))
            self.assertEqual(engine.auto_download(sid)["downloaded"], 0)

        rows = episodes()
        self.assertEqual({guid: row["id"] for guid, row in rows.items()}, initial)
        episode, manual = rows["episode-1"], rows["episode-2"]
        self.assertEqual((episode["status"], episode["skip_reason"]), ("downloaded", ""))
        self.assertTrue(episode["download_request_id"])
        self.assertEqual((manual["status"], manual["skip_reason"], manual["download_request_id"]),
                         ("skipped", "", None))
        submit.assert_called_once()

    def test_stale_pending_binding_waits_for_verified_same_source_refresh(self):
        title = "Bound S01E01 1080p"
        sid = rss_repo.add_rss_subscription(
            "Bound", "https://example.invalid/rss", action="download", download_method="guangya",
            media_tmdb_id="111", skip_existing_episodes=1,
        )
        _, before = self.refresh_feed(sid, title)
        rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "222"})
        for options in ({"present": False}, {"verified": False}, {"infohash": "c" * 40},
                        {"inventory": {"sources": 1, "ready": 0, "unavailable": 1, "truncated": 0}}):
            with self.subTest(options=options), patch("app.modules.download_dispatcher._submit_guangya") as submit:
                result, row = self.refresh_feed(sid, title, auto=True, **options)
                self.assertEqual((result["downloaded"], result["deferred"]), (0, 1))
                self.assertEqual(dict(row), dict(before))
                submit.assert_not_called()

        rss_repo.update_rss_subscription(sid, {"media_tmdb_id": ""})
        for options in ({"present": False}, {"infohash": "c" * 40}):
            with self.subTest(unbound_options=options), patch("app.modules.download_dispatcher._submit_guangya") as submit:
                result, row = self.refresh_feed(sid, title, auto=True, **options)
                self.assertEqual((result["downloaded"], result["deferred"]), (0, 1))
                self.assertEqual(dict(row), dict(before))
                submit.assert_not_called()

    def test_rebind_at_claim_does_not_consume_the_previous_binding(self):
        title = "Bound S01E01 1080p"
        sid = rss_repo.add_rss_subscription(
            "Bound", "https://example.invalid/rss", action="download", download_method="guangya",
            media_tmdb_id="111", skip_existing_episodes=1,
        )
        _, before = self.refresh_feed(sid, title)
        claim = rss_repo.claim_rss_entry

        def rebind_before_claim(entry_id, **kwargs):
            rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "222"})
            return claim(entry_id, **kwargs)

        with (patch.object(rss_repo, "claim_rss_entry", side_effect=rebind_before_claim) as claimed,
              patch("app.modules.download_dispatcher._submit_guangya") as submit):
            result, after = self.refresh_feed(sid, title, auto=True)
            self.assertTrue(result["conflict"])
            self.assertEqual((result["downloaded"], result["deferred"]), (0, 1))
            self.assertEqual(dict(after), dict(before))
            claimed.assert_called_once()
            submit.assert_not_called()

    def test_same_key_semantic_skip_reopens_through_trusted_discovery_only(self):
        sid = rss_repo.add_rss_subscription(
            "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
        )
        eid = self.historical_skip(sid, "Bound S01E01 1080p", reason="相同 TMDB 剧集已在 RSS 队列或下载记录中")
        rss_repo.update_rss_subscription(sid, {"media_tmdb_id": ""})
        _, unbound = self.refresh_feed(sid, "Bound S01E01 1080p")
        self.assertEqual((unbound["id"], unbound["status"], unbound["media_tmdb_id"]), (eid, "skipped", "105556"))
        rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "105556"})
        _, row = self.refresh_feed(sid, "Bound S01E01 1080p")
        self.assertEqual((row["id"], row["status"]), (eid, "pending"))
        self.assertEqual(rss_repo.update_rss_entries_processed([eid], True), 1)
        _, row = self.refresh_feed(sid, "Bound S01E01 1080p")
        self.assertEqual((row["status"], row["skip_reason"]), ("skipped", ""))

    def test_semantic_skip_reopens_when_blocker_is_gone_despite_incomplete_inventory(self):
        for inventory in (
            {"sources": 1, "ready": 0, "unavailable": 1, "truncated": 0},
            {"sources": 1, "ready": 1, "unavailable": 0, "truncated": 1},
        ):
            with self.subTest(inventory=inventory):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="105556", skip_existing_episodes=1,
                )
                eid = self.historical_skip(sid, "Bound S01E01 1080p", reason="相同 TMDB 剧集已在 RSS 队列或下载记录中")
                _, row = self.refresh_feed(sid, "Bound S01E01 1080p", inventory=inventory)
                self.assertEqual((row["id"], row["status"], row["media_key"]), (eid, "pending", "tmdb:105556:tv:S01E001"))

    def test_range_reopens_past_wrong_single_episode_blocker_without_changing_owner(self):
        sid = rss_repo.add_rss_subscription(
            "Bound", "https://example.invalid/rss", media_tmdb_id="105556", skip_existing_episodes=1,
        )
        owner = rss_repo.add_rss_entry_with_media(
            sid, "Bound S01E02", "owner", media_key=build_media_key("105556", "tv", 1, 2),
        )["id"]
        self.assertTrue(rss_repo.claim_rss_entry(owner))
        owner_before = dict(assert_present(rss_repo.get_rss_entry(owner)))
        eid = self.historical_skip(sid, "Bound S01E01-E02 1080p", episode=2,
                                   reason="相同 TMDB 剧集已在 RSS 队列或下载记录中")
        _, row = self.refresh_feed(sid, "Bound S01E01-E02 1080p", positions={(1, 2)})
        self.assertEqual((row["id"], row["status"], row["media_key"]), (eid, "pending", ""))
        self.assertEqual(dict(assert_present(rss_repo.get_rss_entry(owner))), owner_before)

    def test_ranges_participate_in_mixed_series_binding_check(self):
        sid = rss_repo.add_rss_subscription(
            "Mixed", "https://example.invalid/rss", media_tmdb_id="105556", skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[
            RSSEntry(title="Bound S01E01", guid="one", episode="S01E01", series_title="Bound"),
            RSSEntry(title="Other S01E01-E02", guid="pack", episode="S01E01-E02", series_title="Other"),
        ])
        with patch.object(engine, "_bound_tv_title_keys") as titles:
            result = engine.refresh(sid)
        titles.assert_not_called()
        self.assertTrue(result["mixed_feed_bypassed"])
        self.assertEqual(result["detected_series_count"], 2)
        self.assertTrue(all(not row["media_key"] for row in rss_repo.list_rss_entries(sub_id=sid).items))

    def test_refresh_preserves_manual_keyword_consumed_and_changed_source_rows(self):
        scenarios = (
            ("manual", "UPDATE rss_entry_media SET skip_reason='' WHERE rss_entry_id=?"),
            ("keyword", "UPDATE rss_entry_media SET skip_reason='命中当前订阅排除关键词' WHERE rss_entry_id=?"),
            ("request", "UPDATE rss_entries SET download_request_key='btih:old',download_backend='qb' WHERE id=?"),
            ("submitted", "UPDATE rss_entries SET submitted_at='2026-01-01 00:00:00' WHERE id=?"),
            ("failure", "UPDATE rss_entries SET failure_code='qb_outcome_unknown' WHERE id=?"),
            ("retry", "UPDATE rss_entries SET retry_count=1 WHERE id=?"),
            ("failed_at", "UPDATE rss_entries SET failed_at='2026-01-01 00:00:00' WHERE id=?"),
            ("tmdb", "UPDATE rss_entry_media SET tmdb_id='42' WHERE rss_entry_id=?"),
            ("title", "UPDATE rss_entries SET title='Other - 01 [1080p]' WHERE id=?"),
            ("payload", "UPDATE rss_entries SET payload='{}' WHERE id=?"),
            ("source", "UPDATE rss_entries SET payload='{\"torrent_url\":\"magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}' WHERE id=?"),
            ("downloaded", "UPDATE rss_entries SET status='downloaded' WHERE id=?"),
            ("submitting", "UPDATE rss_entries SET status='submitting',processed=0 WHERE id=?"),
        )
        for scenario, sql in scenarios:
            with self.subTest(scenario=scenario):
                sid = rss_repo.add_rss_subscription(
                    "Bound", "https://example.invalid/rss", media_tmdb_id="105556",
                    media_default_season=2, skip_existing_episodes=1,
                )
                eid = self.historical_skip(sid, "Bound - 01 [1080p]")
                with db.get_conn() as conn:
                    conn.execute(sql, (eid,))
                before = dict(rss_repo.list_rss_entries(sub_id=sid).items[0])
                _, row = self.refresh_feed(sid, "Bound - 01 [1080p]")
                self.assertEqual(dict(row), before)
                rss_repo.update_rss_subscription(sid, {"media_tmdb_id": "222"})
                _, rebound = self.refresh_feed(sid, "Bound - 01 [1080p]")
                self.assertEqual(dict(rebound), before)
                rss_repo.update_rss_subscription(sid, {"media_tmdb_id": ""})
                _, unbound = self.refresh_feed(sid, "Bound - 01 [1080p]")
                self.assertEqual(dict(unbound), before)

    def test_media_identity_only_accepts_structured_episode_labels(self) -> None:
        self.assertEqual(parse_episode_label("S02E03", default_season=1), (2, 3))
        self.assertEqual(parse_episode_label("E03", default_season=4), (4, 3))
        self.assertIsNone(parse_episode_label("第 3 集", default_season=1))
        self.assertEqual(
            build_media_key("00105556", "tv", 2, 3),
            "tmdb:105556:tv:S02E003",
        )

    def test_subscription_binding_round_trips_without_changing_legacy_rss_row(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Anime", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=2,
            skip_existing_episodes=1,
        )
        row = rss_repo.get_rss_subscription(sid)
        assert row is not None
        self.assertEqual(str(row["media_tmdb_id"]), "105556")
        self.assertEqual(int(row["media_default_season"]), 2)
        self.assertTrue(bool(row["skip_existing_episodes"]))

        rss_repo.update_rss_subscription(sid, {
            "media_tmdb_id": "", "skip_existing_episodes": 0,
        })
        cleared = rss_repo.get_rss_subscription(sid)
        assert cleared is not None
        self.assertEqual(str(cleared["media_tmdb_id"]), "")
        self.assertFalse(bool(cleared["skip_existing_episodes"]))

    def test_enabled_subscription_snapshot_includes_binding_revision_fields(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Enabled", "https://example.invalid/rss", media_tmdb_id="105556",
            media_default_season=0, skip_existing_episodes=1,
        )
        row = next(item for item in rss_repo.list_enabled_rss_subscriptions() if int(item["id"]) == sid)
        self.assertEqual(str(row["media_tmdb_id"]), "105556")
        self.assertEqual(int(row["media_default_season"]), 0)
        self.assertTrue(bool(row["skip_existing_episodes"]))

    def test_specials_season_zero_is_preserved_in_refresh_revision(self) -> None:
        zero_id = rss_repo.add_rss_subscription(
            "Specials", "https://example.invalid/specials",
            media_tmdb_id="105556", media_default_season=0,
            skip_existing_episodes=1,
        )
        one_id = rss_repo.add_rss_subscription(
            "Season One", "https://example.invalid/season-one",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )

        zero = rss_repo.get_rss_subscription(zero_id)
        one = rss_repo.get_rss_subscription(one_id)
        assert zero is not None
        self.assertEqual(int(zero["media_default_season"]), 0)
        self.assertNotEqual(
            rss_subscription_refresh_revision(zero),
            rss_subscription_refresh_revision(one),
        )

    def test_media_key_dedupes_across_rss_subscriptions(self) -> None:
        first_sub = rss_repo.add_rss_subscription("A", "https://a.invalid/rss")
        second_sub = rss_repo.add_rss_subscription("B", "https://b.invalid/rss")
        media_key = build_media_key("105556", "tv", 1, 7)
        first = rss_repo.add_rss_entry_with_media(
            first_sub, "first", "guid-a", media_key=media_key,
            tmdb_id="105556", season=1, episode=7,
        )
        # 发现 pending 本身不是消费凭据；已经 claim 的条目才阻止另一源。
        self.assertTrue(rss_repo.claim_rss_entry(int(first["id"])))
        second = rss_repo.add_rss_entry_with_media(
            second_sub, "second", "guid-b", media_key=media_key,
            tmdb_id="105556", season=1, episode=7,
        )

        self.assertEqual(first["status"], "pending")
        self.assertEqual(second["status"], "skipped")
        rows = rss_repo.list_rss_entries(sub_id=second_sub).items
        self.assertEqual(str(rows[0]["skip_reason"]), "相同 TMDB 剧集已在 RSS 队列或下载记录中")
        self.assertTrue(bool(rows[0]["processed"]))
        self.assertEqual(rss_repo.update_rss_entries_processed([int(rows[0]["id"])], False), 1)
        restored = rss_repo.list_rss_entries(sub_id=second_sub).items[0]
        self.assertEqual(str(restored["status"]), "pending")
        self.assertEqual(str(restored["skip_reason"]), "")

    def test_media_key_dedupe_blocks_unresolved_backend_outcomes(self) -> None:
        media_key = build_media_key("105556", "tv", 1, 8)
        for failure_code in (
            "qb_outcome_unknown",
            "guangya_outcome_unknown",
            "submission_outcome_unknown",
        ):
            with self.subTest(failure_code=failure_code):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM rss_entry_media")
                    conn.execute("DELETE FROM rss_entries")
                    conn.execute("DELETE FROM rss_items")
                first_sub = rss_repo.add_rss_subscription(
                    f"first-{failure_code}", f"https://first.invalid/{failure_code}"
                )
                second_sub = rss_repo.add_rss_subscription(
                    f"second-{failure_code}", f"https://second.invalid/{failure_code}"
                )
                first = rss_repo.add_rss_entry_with_media(
                    first_sub, "first", f"guid-first-{failure_code}",
                    media_key=media_key, tmdb_id="105556", season=1, episode=8,
                )
                first_id = int(first["id"])
                rss_repo.record_rss_entry_failure(first_id, failure_code, False)

                second = rss_repo.add_rss_entry_with_media(
                    second_sub, "second", f"guid-second-{failure_code}",
                    media_key=media_key, tmdb_id="105556", season=1, episode=8,
                )

                self.assertEqual(second["status"], "skipped")
                self.assertEqual(
                    second["skip_reason"],
                    "相同 TMDB 剧集已在 RSS 队列或下载记录中",
                )

    def test_refresh_skips_exact_episode_already_in_media_library(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Bound", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[RSSEntry(
            title="Bound S01E02 1080p", guid="episode-2", episode="S01E02",
            series_title="Bound", torrent_url="magnet:?xt=urn:btih:" + "a" * 40,
        )])
        engine.parser.last_error_code = ""
        with patch.object(
            engine, "_bound_tv_title_keys", return_value=({"bound"}, True),
        ), patch.object(
            engine, "_existing_library_episodes",
            return_value=({(1, 2)}, {"sources": 1, "ready": 1, "unavailable": 0, "truncated": 0}),
        ):
            result = engine.refresh(sid)

        self.assertEqual(result["library_skipped"], 1)
        self.assertEqual(result["new"], 1)
        rows = rss_repo.list_rss_entries(sub_id=sid).items
        self.assertEqual(str(rows[0]["status"]), "skipped")
        self.assertEqual(str(rows[0]["skip_reason"]), "媒体库已存在该剧集")

    def test_tmdb_alternative_title_allows_binding(self) -> None:
        client = SimpleNamespace(detail_with_alternative_titles=Mock(return_value={
            "id": 105556,
            "name": "Official Series",
            "original_name": "Original Series",
            "alternative_titles": {"results": [{"title": "RSS: Alias"}]},
            "translations": {"translations": [{"data": {"name": "Localized Series"}}]},
        }))
        engine = RSSEngine(tmdb_client=client)

        keys, verified = engine._bound_tv_title_keys("105556")

        self.assertTrue(verified)
        self.assertIn("rssalias", keys)
        self.assertIn("localizedseries", keys)
        client.detail_with_alternative_titles.assert_called_once_with("105556", "tv")

    def test_single_series_title_mismatch_bypasses_tmdb_binding(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Wrong binding", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[RSSEntry(
            title="Other Series S01E02 1080p", guid="other-2", episode="S01E02",
            series_title="Other Series", torrent_url="magnet:?xt=urn:btih:" + "c" * 40,
        )])
        engine.parser.last_error_code = ""
        with patch.object(
            engine, "_bound_tv_title_keys", return_value=({"boundseries"}, True),
        ), patch.object(engine, "_existing_library_episodes") as library_lookup:
            result = engine.refresh(sid)

        library_lookup.assert_not_called()
        self.assertTrue(result["media_binding_bypassed"])
        self.assertEqual(result["binding_bypass_reason"], "tmdb_title_mismatch")
        rows = rss_repo.list_rss_entries(sub_id=sid).items
        self.assertEqual(str(rows[0]["status"]), "pending")
        self.assertEqual(str(rows[0]["skip_reason"]), "")
        with db.get_conn() as conn:
            bound_rows = conn.execute(
                "SELECT COUNT(*) FROM rss_entry_media m "
                "JOIN rss_entries e ON e.id=m.rss_entry_id WHERE e.rss_item_id=?",
                (sid,),
            ).fetchone()[0]
        self.assertEqual(bound_rows, 0)

    def test_tmdb_title_lookup_failure_keeps_feed_entries_pending(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Unverified", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[RSSEntry(
            title="Bound S01E03 1080p", guid="bound-3", episode="S01E03",
            series_title="Bound", torrent_url="magnet:?xt=urn:btih:" + "d" * 40,
        )])
        engine.parser.last_error_code = ""
        with patch.object(
            engine, "_bound_tv_title_keys", return_value=(set(), False),
        ), patch.object(engine, "_existing_library_episodes") as library_lookup:
            result = engine.refresh(sid)

        library_lookup.assert_not_called()
        self.assertTrue(result["media_binding_bypassed"])
        self.assertEqual(result["binding_bypass_reason"], "tmdb_title_unverified")
        rows = rss_repo.list_rss_entries(sub_id=sid).items
        self.assertEqual(str(rows[0]["status"]), "pending")
        self.assertEqual(str(rows[0]["skip_reason"]), "")

    def test_normalized_official_title_enables_media_identity(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Normalized", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=0,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[RSSEntry(
            title="Series A S01E04 1080p", guid="series-a-4", episode="S01E04",
            series_title="Series: A", torrent_url="magnet:?xt=urn:btih:" + "e" * 40,
        )])
        engine.parser.last_error_code = ""
        with patch.object(
            engine, "_bound_tv_title_keys", return_value=({"seriesa"}, True),
        ):
            result = engine.refresh(sid)

        self.assertFalse(result.get("media_binding_bypassed", False))
        with db.get_conn() as conn:
            media = conn.execute(
                "SELECT media_key,tmdb_id,season,episode FROM rss_entry_media"
            ).fetchone()
        self.assertEqual(media["media_key"], "tmdb:105556:tv:S01E004")
        self.assertEqual(media["tmdb_id"], "105556")

    def test_mixed_feed_bypasses_subscription_level_tmdb_binding(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Mixed", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[
            RSSEntry(
                title="Series A S01E02 1080p", guid="series-a-2", episode="S01E02",
                series_title="Series A", torrent_url="magnet:?xt=urn:btih:" + "a" * 40,
            ),
            RSSEntry(
                title="Series B S01E02 1080p", guid="series-b-2", episode="S01E02",
                series_title="Series B", torrent_url="magnet:?xt=urn:btih:" + "b" * 40,
            ),
        ])
        engine.parser.last_error_code = ""
        with patch.object(engine, "_existing_library_episodes") as library_lookup:
            result = engine.refresh(sid)

        library_lookup.assert_not_called()
        self.assertTrue(result["mixed_feed_bypassed"])
        self.assertEqual(result["detected_series_count"], 2)
        self.assertEqual(result["library_skipped"], 0)
        self.assertEqual(result["semantic_duplicates"], 0)
        rows = rss_repo.list_rss_entries(sub_id=sid).items
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(str(row["status"]) == "pending" for row in rows))
        with db.get_conn() as conn:
            bound_rows = conn.execute(
                "SELECT COUNT(*) FROM rss_entry_media m "
                "JOIN rss_entries e ON e.id=m.rss_entry_id WHERE e.rss_item_id=?",
                (sid,),
            ).fetchone()[0]
        self.assertEqual(bound_rows, 0)
        self.assertTrue(all(str(row["skip_reason"] or "") == "" for row in rows))

    def test_unresolved_series_in_feed_bypasses_subscription_level_tmdb_binding(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Partially unresolved", "https://example.invalid/rss",
            media_tmdb_id="105556", media_default_season=1,
            skip_existing_episodes=1,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[
            RSSEntry(
                title="Series A S01E02 1080p", guid="series-a-2", episode="S01E02",
                series_title="Series A", torrent_url="magnet:?xt=urn:btih:" + "a" * 40,
            ),
            RSSEntry(
                title="Unknown S01E03 1080p", guid="unknown-3", episode="S01E03",
                series_title="", torrent_url="magnet:?xt=urn:btih:" + "b" * 40,
            ),
        ])
        engine.parser.last_error_code = ""
        with patch.object(engine, "_existing_library_episodes") as library_lookup:
            result = engine.refresh(sid)

        library_lookup.assert_not_called()
        self.assertTrue(result["media_binding_bypassed"])
        self.assertFalse(result["mixed_feed_bypassed"])
        self.assertEqual(result["binding_bypass_reason"], "series_unresolved")
        self.assertEqual(result["detected_series_count"], 1)
        self.assertEqual(result["unresolved_series_count"], 1)
        rows = rss_repo.list_rss_entries(sub_id=sid).items
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(str(row["status"]) == "pending" for row in rows))
        with db.get_conn() as conn:
            bound_rows = conn.execute(
                "SELECT COUNT(*) FROM rss_entry_media m "
                "JOIN rss_entries e ON e.id=m.rss_entry_id WHERE e.rss_item_id=?",
                (sid,),
            ).fetchone()[0]
        self.assertEqual(bound_rows, 0)

    def test_strict_inventory_uses_provider_id_lookup_without_title_search(self) -> None:
        client = SimpleNamespace(
            find_series_candidates_by_tmdb=Mock(return_value=SeriesSearchResult(
                candidates=[SeriesCandidate(id="series-1", name="Bound", tmdb_id="105556")],
                total=1, truncated=False,
            )),
            list_series_episode_inventory=Mock(return_value=SeriesEpisodeInventory(
                episodes=[(1, 1), (1, 2)], total=2, truncated=False,
                ignored_specials=0, ignored_unknown=0,
            )),
        )
        with patch("app.services._configured_media_sources", return_value=[
            ("jellyfin", "Jellyfin", "http://jellyfin", client),
        ]):
            rows = inspect_series_episode_inventory_by_tmdb("105556")

        self.assertEqual(rows[0]["status"], "ready")
        self.assertEqual(rows[0]["episodes"], [(1, 1), (1, 2)])
        client.find_series_candidates_by_tmdb.assert_called_once_with("105556", limit=20)
        self.assertFalse(hasattr(client, "search_series_candidates"))

        # 未找到剧集也可能是截断结果，不能用来重开历史库内跳过记录。
        client.find_series_candidates_by_tmdb.return_value = SeriesSearchResult(
            candidates=[], total=0, truncated=True,
        )
        with patch("app.services._configured_media_sources", return_value=[
            ("jellyfin", "Jellyfin", "http://jellyfin", client),
        ]):
            positions, check = RSSEngine._existing_library_episodes("105556")
        self.assertEqual(positions, set())
        self.assertEqual(check, {"sources": 1, "ready": 0, "unavailable": 0, "truncated": 1})

    def test_shared_binding_validation_requires_tmdb_for_library_filter(self) -> None:
        base = {"name": "Anime", "urls": "https://example.invalid/rss"}
        with self.assertRaisesRegex(RSSSubscriptionConfigError, "TMDB ID"):
            normalize_rss_subscription_create({
                **base,
                "skip_existing_episodes": True,
            })
        fields = normalize_rss_subscription_create({
            **base,
            "skip_existing_episodes": True,
            "media_tmdb_id": "00105556",
            "media_default_season": 2,
        })
        self.assertEqual(fields["media_tmdb_id"], "105556")
        self.assertEqual(fields["media_default_season"], 2)
        specials = normalize_rss_subscription_create({
            **base,
            "skip_existing_episodes": True,
            "media_tmdb_id": "105556",
            "media_default_season": 0,
        })
        self.assertEqual(specials["media_default_season"], 0)


class RSSTMDBClientLifecycleTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM rss_entry_media")
            conn.execute("DELETE FROM rss_entries")
            conn.execute("DELETE FROM rss_media_bindings")
            conn.execute("DELETE FROM rss_items")

    @staticmethod
    def _detail() -> dict:
        return {
            "id": 105556,
            "name": "Bound",
            "original_name": "Bound",
            "alternative_titles": {"results": []},
            "translations": {"translations": []},
        }

    def test_refresh_closes_lazily_created_tmdb_client(self) -> None:
        sid = rss_repo.add_rss_subscription(
            "Bound",
            "https://example.invalid/rss",
            media_tmdb_id="105556",
            media_default_season=1,
            skip_existing_episodes=0,
        )
        engine = RSSEngine()
        engine.parser.parse = Mock(return_value=[RSSEntry(
            title="Bound S01E01 1080p",
            guid="bound-1",
            episode="S01E01",
            series_title="Bound",
            torrent_url="magnet:?xt=urn:btih:" + "a" * 40,
        )])
        engine.parser.last_error_code = ""
        client = Mock()
        client.detail_with_alternative_titles.return_value = self._detail()

        with patch("app.clients.tmdb.TMDBClient", return_value=client):
            result = engine.refresh(sid)

        self.assertEqual(result["new"], 1)
        client.close.assert_called_once_with()
        self.assertIsNone(engine._tmdb_client)

    def test_injected_tmdb_client_remains_caller_owned(self) -> None:
        client = Mock()
        client.detail_with_alternative_titles.return_value = self._detail()
        engine = RSSEngine(tmdb_client=client)

        keys, verified = engine._bound_tv_title_keys("105556")
        engine.close()

        self.assertTrue(verified)
        self.assertIn("bound", keys)
        client.close.assert_not_called()
