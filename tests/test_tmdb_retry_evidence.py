"""真实 scraper 保留类型化临时故障的等待时间，查询等待本身不发请求。"""
from __future__ import annotations

from collections.abc import Callable
from typing import cast
from unittest.mock import Mock, patch

from requests import Response

from app.clients.tmdb import TMDBClient
from app.discovery.models import (
    ProviderAuthenticationError,
    ProviderInvalidResponse,
    ProviderRateLimited,
)
from app.discovery.providers.base import response_json
from app.modules.scraper import TMDBScraper
from tests.support import IsolatedDatabaseTestCase


class TMDBRetryEvidenceTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = self.enterContext(
            patch("app.modules.scraper.time.monotonic", return_value=1000.0)
        )

    def _scraper(self) -> tuple[TMDBScraper, Mock]:
        client = Mock(spec=TMDBClient)
        client.api_key = "offline-testing"
        client.base_url = "https://tmdb.invalid"
        client.config_error = ""
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        self.addCleanup(scraper.close)
        return scraper, client

    def _operation(
        self, kind: str,
    ) -> tuple[TMDBScraper, Mock, Callable[[], object], Callable[[], int], object, object]:
        scraper, client = self._scraper()
        detail = {"id": 100, "name": "Example Show"}
        if kind == "detail":
            return (
                scraper, client.detail,
                lambda: scraper.get_detail(100, "tv"),
                lambda: scraper.metadata_retry_after_seconds(" 100 ", "tv"),
                {}, detail,
            )
        if kind == "credits":
            return (
                scraper, client.get,
                lambda: scraper.get_detail_with_credits(100, "tv"),
                lambda: scraper.metadata_retry_after_seconds("100", "tv"),
                {}, {**detail, "credits": {"cast": []}},
            )
        if kind == "season":
            return (
                scraper, client.tv_season_detail,
                lambda: scraper.get_tv_season_detail(100, 1),
                lambda: scraper.metadata_retry_after_seconds("100", "tv", 1),
                {}, {"season_number": 1, "episodes": [{"id": 10001, "episode_number": 1}]},
            )
        if kind == "search":
            return (
                scraper, client.search,
                lambda: scraper.search("Example Show", "2026", "tv"),
                lambda: scraper.search_retry_after_seconds("Example Show", "2026", "tv"),
                [], [detail],
            )
        raise AssertionError(f"Unknown test operation: {kind}")

    def test_rate_limit_wait_survives_old_failure_ttl_and_recovers_at_expiry(self) -> None:
        for kind in ("detail", "credits", "season", "search"):
            with self.subTest(kind=kind):
                self.clock.return_value = 1000.0
                scraper, upstream, read, remaining, empty, recovered = self._operation(kind)
                upstream.side_effect = [
                    ProviderRateLimited("Temporary provider limit", retry_after=180), recovered,
                ]
                self.assertEqual(read(), empty)
                self.assertEqual(upstream.call_count, 1)

                for tick, expected in ((1000.0, 180), (1016.0, 164), (1179.5, 1)):
                    self.clock.return_value = tick
                    counters = scraper.performance_snapshot()
                    self.assertEqual(remaining(), expected)
                    self.assertEqual(remaining(), expected)
                    self.assertEqual(scraper.performance_snapshot(), counters)
                    self.assertEqual(upstream.call_count, 1)
                    self.assertEqual(read(), empty)
                    self.assertEqual(upstream.call_count, 1)

                self.clock.return_value = 1180.0
                self.assertEqual(remaining(), 0)
                self.assertEqual(read(), recovered)
                self.assertEqual(upstream.call_count, 2)
                self.assertEqual(remaining(), 0)

    def test_search_wait_uses_the_same_normalized_key_without_cross_query_leak(self) -> None:
        scraper, client = self._scraper()
        client.search.side_effect = ProviderRateLimited("Temporary provider limit", retry_after=180)
        self.assertEqual(scraper.search("  Example\tSHOW  ", " 2026 ", "tv"), [])
        self.assertEqual(scraper.search_retry_after_seconds("example show", "2026", "tv"), 180)
        self.clock.return_value = 1016.0
        counters = scraper.performance_snapshot()
        self.assertEqual(scraper.search_retry_after_seconds("EXAMPLE   show", "2026", "tv"), 164)
        for title, year, media_type in (
            ("Another Show", "2026", "tv"),
            ("Example Show", "2025", "tv"),
            ("Example Show", "2026", "movie"),
        ):
            with self.subTest(title=title, year=year, media_type=media_type):
                self.assertEqual(scraper.search_retry_after_seconds(title, year, media_type), 0)
        self.assertEqual(scraper.performance_snapshot(), counters)
        self.assertEqual(scraper.search("example show", "2026", "tv"), [])
        client.search.assert_called_once_with("  Example\tSHOW  ", " 2026 ", "tv")

    def test_http_retry_after_survives_forced_season_refresh(self) -> None:
        for status in (429, 503):
            with self.subTest(status=status):
                self.clock.return_value = 1000.0
                scraper, client = self._scraper()
                response = Response()
                response.status_code = status
                response.headers["Retry-After"] = "240"
                client.tv_season_detail.side_effect = lambda *_args: response_json(response)

                self.assertEqual(scraper.get_tv_season_detail("100", 1), {})
                self.assertEqual(scraper.metadata_retry_after_seconds("100", "tv", 1), 240)
                self.clock.return_value = 1239.25
                self.assertEqual(scraper.get_tv_season_detail("100", 1, force_refresh=True), {})
                self.assertEqual(scraper.metadata_retry_after_seconds("100", "tv", 1), 1)
                self.assertEqual(client.tv_season_detail.call_count, 1)

    def test_permanent_errors_and_legitimate_empty_results_do_not_authorize_retry(self) -> None:
        for kind in ("detail", "credits", "season", "search"):
            for failure in ("authentication", "invalid_response", "empty"):
                with self.subTest(kind=kind, failure=failure):
                    self.clock.return_value = 1000.0
                    scraper, upstream, read, remaining, empty, _ = self._operation(kind)
                    if failure == "authentication":
                        upstream.side_effect = ProviderAuthenticationError(
                            "Authentication failed", retry_after=180,
                        )
                    elif failure == "invalid_response":
                        upstream.side_effect = ProviderInvalidResponse(
                            "Invalid provider response", retry_after=180,
                        )
                    else:
                        upstream.return_value = empty
                    self.assertEqual(read(), empty)
                    counters = scraper.performance_snapshot()
                    self.assertEqual(remaining(), 0)
                    self.clock.return_value = 1016.0
                    self.assertEqual(remaining(), 0)
                    self.assertEqual(scraper.performance_snapshot(), counters)
                    self.assertEqual(upstream.call_count, 1)

    def test_reading_open_circuit_wait_does_not_count_as_a_rejected_request(self) -> None:
        scraper, client = self._scraper()
        client.detail.side_effect = ProviderRateLimited("Temporary provider limit", retry_after=180)
        for tmdb_id in (100, 101, 102):
            self.assertEqual(scraper.get_detail(tmdb_id, "tv"), {})
        self.assertEqual(client.detail.call_count, 3)
        self.clock.return_value = 1016.0
        counters = scraper.performance_snapshot()
        for _ in range(2):
            self.assertEqual(scraper.metadata_retry_after_seconds("999", "tv"), 164)
            self.assertEqual(scraper.metadata_retry_after_seconds("999", "tv", 2), 164)
            self.assertEqual(scraper.search_retry_after_seconds("Unrequested Show", "", "tv"), 164)
        self.assertEqual(scraper.performance_snapshot(), counters)
        self.assertEqual(client.detail.call_count, 3)
        client.search.assert_not_called()
        client.tv_season_detail.assert_not_called()
