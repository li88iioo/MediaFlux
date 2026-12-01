"""真实 TMDB Client 的 HTTP 失败不能把永久重定向变成研究队列重试。"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import requests

from app import config
from app import database as db
from app.clients.tmdb import TMDBClient
from app.discovery.models import ProviderInvalidResponse
from app.modules import episode_research_service as service
from app.modules.episode_research import EpisodeEvidenceReader
from tests.support import IsolatedDatabaseTestCase
from tests.test_episode_research_validation import case_payload


class _HTTPSession:
    def __init__(self, outcome: int | requests.RequestException):
        self.outcome = outcome
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.proxies: dict[str, str] = {}
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append((url, kwargs))
        if isinstance(self.outcome, requests.RequestException):
            raise self.outcome
        response = requests.Response()
        response.status_code = self.outcome
        response.url = url
        response._content = b"{}"
        if 300 <= self.outcome < 400:
            response.headers["Location"] = "https://redirect.fixture.invalid/3/tv/100"
        if self.outcome == 429:
            response.headers["Retry-After"] = "180"
        return response

    def close(self) -> None:
        self.closed = True


class TMDBResearchHTTPFailureTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM episode_research_cache")
            conn.execute("DELETE FROM agent_web_search_daily_usage WHERE provider='episode_research'")
        values = {
            "AGENT_LLM_ENABLED": "1", "AGENT_RECOGNITION_REVIEW_ENABLED": "1",
            "AGENT_EPISODE_RESEARCH_ENABLED": "1", "AGENT_LLM_API_URL": "https://model.fixture.invalid",
            "AGENT_LLM_MODEL": "fixture", "AGENT_EPISODE_RESEARCH_DAILY_LIMIT": "10",
        }
        self.enterContext(patch.object(config, "get", side_effect=lambda key, default="": values.get(key, default)))
        self.enterContext(patch.object(config, "get_bool", side_effect=lambda key, default=False: str(values.get(key, default)).lower() in {"1", "true"}))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("HTTP fixture forbids network")))
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("HTTP fixture forbids real requests")))
        service._flights.clear()
        self.addCleanup(service._flights.clear)

    def _client(self, session: _HTTPSession) -> TMDBClient:
        client = TMDBClient(api_key="fixture-key", base_url="https://tmdb.fixture.invalid/3",
                            proxy_url="", session=session, retries=2)
        self.addCleanup(client.close)
        return client

    async def _read_candidate(self, payload, *, reader):
        try:
            reader.inspect_candidate(0)
        finally:
            reader.close()
        raise AssertionError("HTTP failure unexpectedly returned evidence")

    def _case(self, outcome: int | requests.RequestException, index: int) -> tuple[_HTTPSession, Callable[[], dict[str, Any]]]:
        payload = case_payload()
        payload["files"][0]["size"] += index
        session = _HTTPSession(outcome)
        client = self._client(session)

        def research() -> dict[str, Any]:
            return service.research_confirmation_episodes(
                payload, runner=self._read_candidate,
                reader_factory=lambda case: EpisodeEvidenceReader(case, client=client),
            )

        return session, research

    def test_client_rejects_redirect_without_following_or_immediate_retry(self):
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                session = _HTTPSession(status)
                client = self._client(session)
                with self.assertRaises(ProviderInvalidResponse):
                    client.get("/tv/100")
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(session.calls[0][0], "https://tmdb.fixture.invalid/3/tv/100")
                self.assertIs(session.calls[0][1]["allow_redirects"], False)

    def test_research_redirect_is_not_retryable_including_cached_result(self):
        for index, status in enumerate((301, 302)):
            with self.subTest(status=status):
                session, research = self._case(status, index)
                first = research()
                second = research()
                for result in (first, second):
                    self.assertEqual(result["reason_code"], "tmdb_invalid_response")
                    self.assertFalse(result["retryable"])
                    self.assertEqual(result["retry_after_seconds"], 0)
                self.assertTrue(second["cached"])
                self.assertEqual(len(session.calls), 1)
                self.assertIs(session.calls[0][1]["allow_redirects"], False)

    def test_research_rate_limits_server_errors_and_timeout_remain_retryable(self):
        for index, (outcome, delay) in enumerate(((429, 180), (500, 60), (503, 60), (requests.Timeout("private endpoint detail"), 60))):
            with self.subTest(outcome=type(outcome).__name__ if isinstance(outcome, Exception) else outcome):
                session, research = self._case(outcome, index)
                first = research()
                second = research()
                self.assertEqual(first["reason_code"], "tmdb_unavailable")
                self.assertTrue(first["retryable"])
                self.assertEqual(first["retry_after_seconds"], delay)
                self.assertTrue(second["cached"])
                self.assertTrue(second["retryable"])
                self.assertGreater(second["retry_after_seconds"], 0)
                self.assertLessEqual(second["retry_after_seconds"], delay)
                self.assertEqual(len(session.calls), 1)
                self.assertIs(session.calls[0][1]["allow_redirects"], False)
                self.assertNotIn("private endpoint detail", str(first))
