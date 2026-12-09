from __future__ import annotations

from tests.support import seed_external_mapping
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import database
from app.discovery.cache import DiscoveryCache
from app.discovery.models import DiscoveryPage, MediaCard, ProviderHealth
from app.repositories import discovery as discovery_repository


class DiscoveryModelTests(unittest.TestCase):
    def test_media_card_round_trip_preserves_provider_identity(self):
        card = MediaCard(
            provider="douban",
            external_id="1292052",
            media_type="movie",
            title="肖申克的救赎",
            original_title="The Shawshank Redemption",
            year="1994",
            overview="希望让人自由。",
            poster_key="douban/movie/1292052",
            rating=9.7,
            rating_source="douban",
            release_date="1994-09-10",
            tmdb_id="278",
            douban_id="1292052",
            state="watchlisted",
        )
        restored = MediaCard.from_dict(card.to_dict())
        self.assertEqual(restored, card)
        self.assertEqual(restored.stable_id, "douban:movie:1292052")

    def test_old_cached_cards_keep_unknown_season_defaults(self):
        old_payload = {"provider": "tmdb", "external_id": "75787", "media_type": "tv", "title": "狐妖小红娘", "year": "2015", "stable_id": "tmdb:tv:75787"}
        card = MediaCard.from_dict(old_payload)
        self.assertEqual(card.title, old_payload["title"])
        self.assertEqual(card.stable_id, old_payload["stable_id"])
        self.assertIsNone(card.number_of_seasons)
        self.assertIsNone(card.number_of_episodes)
        self.assertIsNone(card.seasons)
        self.assertIsNone(card.origin_country)
        self.assertIsNone(card.original_language)
        self.assertIsNone(card.genre_ids)

    def test_cached_page_normalizes_json_scalars_without_mutating_payload(self):
        payload = json.loads('''{
            "items": [{
                "provider": " TMDB ", "external_id": 550, "media_type": " MOVIE ",
                "title": " Movie ", "tmdb_id": 550, "douban_id": 0, "bangumi_id": null,
                "weekday": "3", "rating": "8.5", "unused": "ignored"
            }],
            "page": "2", "has_more": 1, "cached": 0, "stale": "",
            "provider": {"name": "tmdb", "status": "degraded", "retry_after": "9"}
        }''')
        original = json.dumps(payload, sort_keys=True)
        page = DiscoveryPage.from_dict(payload)
        card = page.items[0]
        self.assertEqual(card.stable_id, "tmdb:movie:550")
        self.assertEqual((card.title, card.tmdb_id, card.douban_id, card.bangumi_id), ("Movie", "550", "", ""))
        self.assertEqual((card.weekday, card.rating, page.page, page.provider.retry_after), (3, 8.5, 2, 9))
        self.assertIs(page.has_more, True)
        self.assertIs(page.cached, False)
        self.assertIs(page.stale, False)
        self.assertEqual(json.dumps(payload, sort_keys=True), original)
        self.assertEqual(DiscoveryPage.from_dict(page.to_dict()), page)

    def test_cached_card_rejects_invalid_weekday_after_numeric_conversion(self):
        for weekday in ("0", "8", "invalid"):
            with self.subTest(weekday=weekday), self.assertRaises(ValueError):
                MediaCard.from_dict({
                    "provider": "tmdb", "external_id": 550, "media_type": "movie",
                    "title": "Movie", "weekday": weekday,
                })

    def test_cached_page_requires_provider_object(self):
        with self.assertRaises(TypeError):
            DiscoveryPage.from_dict({"provider": [["name", "tmdb"]]})

    def test_cached_page_preserves_identity_error_before_numeric_errors(self):
        invalid_card = {"provider": "", "external_id": "42", "media_type": "tv", "title": "Movie"}
        payloads = (
            {"items": [{**invalid_card, "weekday": "invalid"}], "provider": {"name": "tmdb"}},
            {"items": [invalid_card], "provider": {"name": "tmdb", "retry_after": "invalid"}},
        )
        for payload in payloads:
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "^provider is required$"):
                DiscoveryPage.from_dict(payload)
        with self.assertRaisesRegex(ValueError, "^unsupported provider status: invalid$"):
            DiscoveryPage.from_dict({
                "provider": {"name": "tmdb", "status": "invalid", "retry_after": "invalid"},
            })

    def test_cached_card_missing_required_field_precedes_weekday_conversion(self):
        with self.assertRaisesRegex(TypeError, "title"):
            MediaCard.from_dict({
                "provider": "tmdb", "external_id": "42", "media_type": "tv", "weekday": "invalid",
            })

    def test_tv_season_counts_survive_json_page_cache_round_trip(self):
        card = MediaCard(
            provider="tmdb", external_id="75787", media_type="tv", title="狐妖小红娘",
            number_of_seasons=1, number_of_episodes=183,
            seasons=(
                {"season_number": 0, "name": "特别篇", "episode_count": 29, "air_date": ""},
                {"season_number": 1, "name": "全集", "episode_count": 183, "air_date": "2015-06-25"},
            ),
        )
        page = DiscoveryPage(items=(card,), provider=ProviderHealth(name="tmdb"))
        restored = DiscoveryPage.from_dict(json.loads(json.dumps(page.to_dict())))
        self.assertEqual(restored, page)
        self.assertEqual(restored.items[0].to_dict()["seasons"], card.to_dict()["seasons"])
        self.assertEqual(restored.items[0].number_of_episodes, 183)

    def test_media_card_rejects_unknown_media_type(self):
        with self.assertRaises(ValueError):
            MediaCard(provider="tmdb", external_id="1", media_type="book", title="x")

    def test_discovery_page_serializes_provider_health(self):
        page = DiscoveryPage(
            items=(MediaCard(provider="tmdb", external_id="1", media_type="movie", title="A"),),
            page=1,
            has_more=True,
            cached=True,
            stale=False,
            provider=ProviderHealth(name="tmdb", status="healthy"),
        )
        payload = page.to_dict()
        self.assertEqual(payload["provider"], {"name": "tmdb", "status": "healthy", "message": "", "retry_after": 0})
        self.assertEqual(payload["items"][0]["stable_id"], "tmdb:movie:1")
        with self.assertRaises(AttributeError):
            getattr(page.items, "append")(MediaCard(provider="tmdb", external_id="2", media_type="movie", title="B"))


class DiscoveryDatabaseTests(unittest.TestCase):
    def test_init_db_creates_discovery_tables_and_unique_constraints(self):
        with tempfile.TemporaryDirectory() as root:
            test_db = Path(root) / "discovery.db"
            with patch("app.database.DB_PATH", test_db):
                database.init_db()
                with database.get_conn() as conn:
                    tables = {
                        row["name"] for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    self.assertTrue({"discovery_cache", "media_external_ids", "media_watchlist"} <= tables)
                    discovery_repository.add_media_watchlist("tmdb", "1", "movie", "A", "2026", "poster")
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            "INSERT INTO media_watchlist(provider,external_id,media_type,title,year,poster_key,created_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            ("tmdb", "1", "movie", "A", "2026", "poster", database.now()),
                        )
                    conn.execute(
                        "INSERT INTO discovery_cache(cache_key,provider,payload,fetched_at,expires_at,stale_until) "
                        "VALUES('same','tmdb','{}','2026-01-01','2026-01-02','2026-01-03')"
                    )
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            "INSERT INTO discovery_cache(cache_key,provider,payload,fetched_at,expires_at,stale_until) "
                            "VALUES('same','tmdb','{}','2026-01-01','2026-01-02','2026-01-03')"
                        )
                    conn.execute(
                        "INSERT INTO media_external_ids(provider,external_id,media_type,updated_at) "
                        "VALUES('douban','7','movie',?)", (database.now(),)
                    )
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(
                            "INSERT INTO media_external_ids(provider,external_id,media_type,updated_at) "
                            "VALUES('douban','7','movie',?)", (database.now(),)
                        )

    def test_watchlist_and_external_mapping_helpers_are_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            test_db = Path(root) / "discovery.db"
            with patch("app.database.DB_PATH", test_db):
                database.init_db()
                discovery_repository.add_media_watchlist("bangumi", "42", "tv", "番组", "2026", "bgm/42")
                discovery_repository.add_media_watchlist("bangumi", "42", "tv", "番组更新", "2026", "bgm/42")
                self.assertEqual(discovery_repository.list_media_watchlist_keys([("bangumi", "42", "tv")]), {"bangumi:tv:42"})
                self.assertEqual(len(discovery_repository.list_media_watchlist()), 1)
                self.assertTrue(discovery_repository.delete_media_watchlist("bangumi", "42", "tv"))
                self.assertFalse(discovery_repository.delete_media_watchlist("bangumi", "42", "tv"))

                seed_external_mapping("douban", "7", "movie", "551", "旧候选", "2000", 0.99, False)
                row = discovery_repository.get_media_external_id("douban", "7", "movie")
                assert row is not None
                self.assertEqual(row["tmdb_id"], "551")
                snapshot = dict(row)
                self.assertTrue(discovery_repository.confirm_media_external_id_if_unchanged(
                    "douban", "7", "movie", "550", "Confirmed", "1999", snapshot,
                ))
                self.assertFalse(discovery_repository.confirm_media_external_id_if_unchanged(
                    "douban", "7", "movie", "999", "Stale", "2020", snapshot,
                ))
                row = discovery_repository.get_media_external_id("douban", "7", "movie")
                assert row is not None
                self.assertEqual((row["tmdb_id"], row["confirmed"]), ("550", 1))


    def test_watchlist_conditions_cover_hidden_metadata_and_recreated_rows(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("app.database.DB_PATH", Path(root) / "discovery.db"):
                database.init_db()
                number = discovery_repository.add_media_watchlist(
                    "tmdb", "42", "tv", "Original", "2026", "poster", expected_absent=True,
                )
                self.assertIsNotNone(number)
                snapshot = discovery_repository.media_watchlist_snapshot(discovery_repository.get_media_watchlist_by_id(number))
                self.assertIsNone(discovery_repository.add_media_watchlist(
                    "tmdb", "42", "tv", "Overwrite", expected_absent=True,
                ))
                saved = discovery_repository.get_media_watchlist_by_id(number)
                assert saved is not None
                self.assertEqual(saved["title"], "Original")
                with database.get_conn() as conn:
                    conn.execute("UPDATE media_watchlist SET poster_key=? WHERE id=?", ("new-poster", number))
                self.assertFalse(discovery_repository.delete_media_watchlist(
                    "tmdb", "42", "tv", expected_snapshot=snapshot,
                ))
                current = discovery_repository.media_watchlist_snapshot(discovery_repository.get_media_watchlist_by_id(number))
                with database.get_conn() as conn:
                    conn.execute("UPDATE media_watchlist SET external_id='43' WHERE id=?", (number,))
                self.assertFalse(discovery_repository.delete_media_watchlist(
                    "tmdb", "43", "tv", expected_snapshot=current,
                ))
                with database.get_conn() as conn:
                    conn.execute("UPDATE media_watchlist SET external_id='42' WHERE id=?", (number,))
                self.assertTrue(discovery_repository.delete_media_watchlist("tmdb", "42", "tv"))
                replacement = discovery_repository.add_media_watchlist("tmdb", "42", "tv", "Original", "2026", "poster")
                assert replacement is not None
                self.assertNotEqual(replacement, number)
                self.assertFalse(discovery_repository.delete_media_watchlist(
                    "tmdb", "42", "tv", expected_snapshot=snapshot,
                ))
                current = discovery_repository.media_watchlist_snapshot(discovery_repository.get_media_watchlist_by_id(replacement))
                self.assertTrue(discovery_repository.delete_media_watchlist(
                    "tmdb", "42", "tv", expected_snapshot=current,
                ))
                self.assertFalse(discovery_repository.delete_media_watchlist(
                    "tmdb", "42", "tv", expected_snapshot=current,
                ))


class DiscoveryCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "cache.db"
        self.db_patch = patch("app.database.DB_PATH", self.db_path)
        self.db_patch.start()
        database.init_db()
        self.now = datetime(2026, 7, 25, 12, 0, 0)
        self.cache = DiscoveryCache(clock=lambda: self.now)

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def test_cache_key_is_stable_for_filter_order(self):
        first = self.cache.make_key("tmdb", "discover", "movie", 1, {"genre": "16", "language": "ja"})
        second = self.cache.make_key("tmdb", "discover", "movie", 1, {"language": "ja", "genre": "16"})
        self.assertEqual(first, second)
        self.assertNotEqual(first, self.cache.make_key("tmdb", "discover", "movie", 2, {"genre": "16", "language": "ja"}))
        self.assertNotEqual(first, self.cache.make_key("tmdb", "discover", "movie", 1, {"genre": "35", "language": "ja"}))

    def test_detail_cache_key_is_scoped_by_provider_type_and_external_id(self):
        douban = self.cache.make_detail_key("douban", "movie", "42")
        self.assertEqual(douban, self.cache.make_detail_key("DOUBAN", "movie", "42"))
        self.assertNotEqual(douban, self.cache.make_detail_key("tmdb", "movie", "42"))
        self.assertNotEqual(douban, self.cache.make_detail_key("douban", "tv", "42"))
        self.assertNotEqual(douban, self.cache.make_detail_key("douban", "movie", "43"))

    def test_detail_metadata_batch_uses_identity_and_cache_expiry(self):
        douban = ("douban", "movie", "42")
        tmdb = ("tmdb", "movie", "42")
        self.cache.set_detail_metadata(
            *douban, year="2026", release_date="2026-03-04",
            ttl_seconds=60, stale_seconds=120,
        )

        self.assertEqual(
            self.cache.get_detail_metadata([douban, tmdb]),
            {douban: {"year": "2026", "release_date": "2026-03-04", "stale": False}},
        )
        self.now += timedelta(seconds=61)
        self.assertEqual(self.cache.get_detail_metadata([douban]), {
            douban: {"year": "2026", "release_date": "2026-03-04", "stale": True},
        })
        self.now += timedelta(seconds=60)
        self.assertEqual(self.cache.get_detail_metadata([douban]), {})

    def test_detail_metadata_ignores_malformed_or_mismatched_cache_payload(self):
        identity = ("douban", "movie", "42")
        key = self.cache.make_detail_key(*identity)
        discovery_repository.upsert_discovery_cache(
            key, identity[0], "not-json", self.now.strftime("%Y-%m-%d %H:%M:%S"),
            (self.now + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S"),
            (self.now + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.assertEqual(self.cache.get_detail_metadata([identity]), {})

        self.cache.set_success(
            key, identity[0],
            {"identity": ["tmdb", "movie", "42"], "year": "2026"},
            ttl_seconds=60, stale_seconds=120,
        )
        self.assertEqual(self.cache.get_detail_metadata([identity]), {})

    def test_cache_distinguishes_fresh_stale_and_expired(self):
        key = self.cache.make_key("tmdb", "popular", "movie", 1, {})
        self.cache.set_success(key, "tmdb", {"items": [{"title": "A"}]}, ttl_seconds=60, stale_seconds=180)
        fresh = self.cache.get(key)
        assert fresh.payload is not None
        self.assertEqual((fresh.status, fresh.payload["items"][0]["title"]), ("fresh", "A"))

        self.now += timedelta(seconds=61)
        stale = self.cache.get(key)
        self.assertEqual(stale.status, "stale")

        self.now += timedelta(seconds=121)
        expired = self.cache.get(key)
        self.assertEqual(expired.status, "expired")
        self.assertIsNone(expired.payload)

    def test_error_write_preserves_usable_stale_payload(self):
        key = self.cache.make_key("douban", "movie_hot", "movie", 1, {})
        self.cache.set_success(key, "douban", {"items": [{"title": "old"}]}, ttl_seconds=1, stale_seconds=100)
        self.now += timedelta(seconds=2)
        self.cache.set_error(key, "douban", "timeout", ttl_seconds=10)
        lookup = self.cache.get(key)
        assert lookup.payload is not None
        self.assertEqual((lookup.status, lookup.payload["items"][0]["title"], lookup.last_error), ("stale", "old", "timeout"))

    def test_error_can_explicitly_discard_unusable_prior_payload(self):
        key = self.cache.make_key("calendar:youku", "anime", "tv", 1, {})
        self.cache.set_success(key, "calendar:youku", {"entries": []}, ttl_seconds=3600, stale_seconds=86400)
        self.cache.set_error(key, "calendar:youku", "invalid week", ttl_seconds=30, preserve_stale=False)
        lookup = self.cache.get(key)
        self.assertEqual(lookup.status, "error")
        self.assertIsNone(lookup.payload)
        self.now += timedelta(seconds=31)
        self.assertEqual(self.cache.get(key).status, "expired")

    def test_error_write_replaces_payload_after_stale_window(self):
        key = self.cache.make_key("tmdb", "popular", "movie", 1, {})
        self.cache.set_success(
            key, "tmdb", {"items": [{"title": "expired"}]},
            ttl_seconds=1, stale_seconds=10,
        )
        self.now += timedelta(seconds=11)

        self.cache.set_error(
            key, "tmdb", "invalid upstream payload", ttl_seconds=30,
            code="invalid_response", status_code=502,
        )

        lookup = self.cache.get(key)
        self.assertEqual(lookup.status, "error")
        self.assertIsNone(lookup.payload)
        self.assertEqual((lookup.error_code, lookup.status_code), ("invalid_response", 502))

    def test_error_only_cache_is_not_reported_as_fresh_success(self):
        key = self.cache.make_key("tmdb", "popular", "movie", 1, {})
        self.cache.set_error(
            key, "tmdb", "api_key=secret-value", ttl_seconds=30,
            code="rate_limited", status_code=429, retry_after=42,
        )
        lookup = self.cache.get(key)
        self.assertEqual(lookup.status, "error")
        self.assertEqual((lookup.error_code, lookup.status_code, lookup.retry_after), ("rate_limited", 429, 42))
        self.assertIsNone(lookup.payload)
        self.assertNotIn("secret-value", lookup.last_error)
        self.now += timedelta(seconds=31)
        self.assertEqual(self.cache.get(key).retry_after, 11)
        self.now += timedelta(seconds=11)
        self.assertEqual(self.cache.get(key).status, "expired")

    def test_malformed_payload_is_a_cache_miss(self):
        key = "bad"
        discovery_repository.upsert_discovery_cache(
            key, "tmdb", "{bad json", self.now.strftime("%Y-%m-%d %H:%M:%S"),
            (self.now + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S"),
            (self.now + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S"), "",
        )
        self.assertEqual(self.cache.get(key).status, "miss")

    def test_purge_removes_expired_entries_and_caps_oldest_rows(self):
        with database.get_conn() as conn:
            rows = [
                (
                    "expired", "tmdb", "{}", "2026-01-01 00:00:00",
                    "2026-01-02 00:00:00", "2026-01-03 00:00:00",
                ),
                (
                    "old-live", "tmdb", "{}", "2026-06-01 00:00:00",
                    "2026-12-01 00:00:00", "2026-12-02 00:00:00",
                ),
                (
                    "new-live", "tmdb", "{}", "2026-07-01 00:00:00",
                    "2026-12-01 00:00:00", "2026-12-02 00:00:00",
                ),
            ]
            conn.executemany(
                "INSERT INTO discovery_cache("
                "cache_key,provider,payload,fetched_at,expires_at,stale_until"
                ") VALUES(?,?,?,?,?,?)",
                rows,
            )

        deleted = discovery_repository.purge_discovery_cache(
            "2026-07-25 12:00:00", max_rows=1, batch_size=10
        )

        self.assertEqual(deleted, 2)
        with database.get_conn() as conn:
            remaining = [
                row["cache_key"]
                for row in conn.execute(
                    "SELECT cache_key FROM discovery_cache ORDER BY cache_key"
                )
            ]
        self.assertEqual(remaining, ["new-live"])

    def test_cache_maintenance_is_rate_limited(self):
        with patch.object(discovery_repository, "purge_discovery_cache") as purge:
            self.cache.set_success(
                "one", "tmdb", {"items": []},
                ttl_seconds=60, stale_seconds=120,
            )
            self.cache.set_success(
                "two", "tmdb", {"items": []},
                ttl_seconds=60, stale_seconds=120,
            )
            self.assertEqual(purge.call_count, 1)

            self.now += timedelta(hours=1, seconds=1)
            self.cache.set_error("three", "tmdb", "timeout")

        self.assertEqual(purge.call_count, 2)

    def test_singleflight_serializes_same_key(self):
        entered: list[str] = []
        first_ready = threading.Event()
        release_first = threading.Event()

        def first():
            with self.cache.singleflight("same"):
                entered.append("first")
                first_ready.set()
                release_first.wait(1)

        def second():
            first_ready.wait(1)
            with self.cache.singleflight("same"):
                entered.append("second")

        a = threading.Thread(target=first)
        b = threading.Thread(target=second)
        a.start(); b.start()
        first_ready.wait(1)
        self.assertEqual(entered, ["first"])
        release_first.set()
        a.join(1); b.join(1)
        self.assertEqual(entered, ["first", "second"])
        self.assertEqual(self.cache._locks, {})
        self.assertEqual(self.cache._lock_users, {})

    def test_singleflight_cleans_up_after_exception(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with self.cache.singleflight("error"):
                raise RuntimeError("boom")
        self.assertEqual(self.cache._locks, {})
        self.assertEqual(self.cache._lock_users, {})


class ProviderErrorSafetyTests(unittest.TestCase):
    def test_safe_message_redacts_credentials(self):
        from app.discovery.models import ProviderUnavailable
        error = ProviderUnavailable(
            "request failed https://api.example.test/path?api_key=secret-value&_sig=signed Authorization: Bearer token-value"
        )
        self.assertNotIn("secret-value", error.safe_message)
        self.assertNotIn("signed", error.safe_message)
        self.assertNotIn("token-value", error.safe_message)
        self.assertIn("********", error.safe_message)


if __name__ == "__main__":
    unittest.main()
