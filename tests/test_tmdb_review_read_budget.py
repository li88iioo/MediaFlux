"""复审 HTTP 预算跨线程共享、跨案例隔离，失败不变成无限重试。"""

import asyncio
import time
from unittest.mock import Mock

import pytest
import requests

from app.agent.kernel.state_types import CancellationToken
from app.clients.tmdb import (
    TMDBClient, TMDBReadBudgetExceeded, bounded_tmdb_reads, current_tmdb_read_budget,
)
from app.discovery.models import ProviderTimeout


def client():
    session = Mock(spec=requests.Session)
    response = Mock(status_code=200)
    response.json.return_value = {"id": 100}
    session.get.return_value = response
    return TMDBClient(api_key="offline-test", base_url="https://tmdb.invalid/3", proxy_url="",
                      session=session, timeout=15, retries=2), session


def test_parallel_to_thread_cannot_exceed_one_case_http_budget():
    reader, http = client()

    async def run():
        with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=5) as budget:
            rows = await asyncio.gather(*(asyncio.to_thread(reader.get, "/tv/100") for _ in range(30)),
                                        return_exceptions=True)
            assert budget.requests == 5 and budget.exhausted == "requests"
        assert current_tmdb_read_budget() is None
        return rows

    results = asyncio.run(run())
    assert sum(isinstance(row, dict) for row in results) == 5
    assert sum(isinstance(row, TMDBReadBudgetExceeded) for row in results) == 25
    assert http.get.call_count == 5


def test_simultaneous_cases_keep_independent_budgets():
    async def case(limit):
        reader, http = client()
        with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=limit) as budget:
            await asyncio.sleep(0)
            rows = await asyncio.gather(*(asyncio.to_thread(reader.get, "/tv/100") for _ in range(4)),
                                        return_exceptions=True)
            return budget.requests, http.get.call_count, sum(isinstance(row, dict) for row in rows)

    async def run():
        return await asyncio.gather(case(1), case(3))

    assert asyncio.run(run()) == [(1, 1, 1), (3, 3, 3)]


def test_review_scope_disables_implicit_retries_without_changing_ordinary_client():
    reader, http = client()
    http.get.side_effect = requests.Timeout("offline timeout")
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=5) as budget:
        with pytest.raises(ProviderTimeout):
            reader.get("/tv/100")
        assert budget.requests == 1
    assert http.get.call_count == 1
    with pytest.raises(ProviderTimeout):
        reader.get("/tv/100")
    assert http.get.call_count == 4  # 原普通客户端仍执行配置的首试 + 两次重试。


def test_expired_budget_stops_before_http_and_is_not_a_provider_outage():
    reader, http = client()
    with bounded_tmdb_reads(deadline_at=time.monotonic() - 1, max_requests=5) as budget:
        with pytest.raises(TMDBReadBudgetExceeded, match="deadline"):
            reader.get("/tv/100")
        assert budget.requests == 0 and budget.exhausted == "deadline"
    http.get.assert_not_called()


def test_cancelled_case_stops_before_new_http_and_restores_context():
    reader, http = client()
    token = CancellationToken()
    token.cancel("user stopped the task")
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=5) as budget:
        budget.cancellation = token
        with pytest.raises(asyncio.CancelledError):
            reader.get("/tv/100")
        assert budget.requests == 0
    assert current_tmdb_read_budget() is None
    http.get.assert_not_called()


def test_nested_reader_cannot_reset_the_enclosing_case_budget():
    reader, http = client()
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=1) as outer:
        reader.get("/tv/100")
        with bounded_tmdb_reads(deadline_at=time.monotonic() + 300, max_requests=100) as inner:
            assert inner is outer
            with pytest.raises(TMDBReadBudgetExceeded):
                reader.get("/tv/100/season/1")
    assert http.get.call_count == 1


def test_http_timeout_uses_the_tighter_deadline():
    reader, http = client()
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 10, max_requests=5):
        reader.get("/tv/100", deadline_at=time.monotonic() + 2)
    assert 0 < http.get.call_args.kwargs["timeout"] <= 2
    assert http.get.call_args.kwargs["allow_redirects"] is False


def test_expired_reader_deadline_uses_local_budget_error_inside_and_outside_scope():
    reader, http = client()
    expired = time.monotonic() - 1
    with pytest.raises(TMDBReadBudgetExceeded, match="deadline"):
        reader.get("/tv/100", deadline_at=expired)
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 30, max_requests=5) as budget:
        with pytest.raises(TMDBReadBudgetExceeded, match="deadline"):
            reader.get("/tv/100", deadline_at=expired)
        assert budget.requests == 0 and budget.exhausted == "deadline"
    http.get.assert_not_called()


@pytest.mark.parametrize("upstream_timeout", [False, True])
def test_deadline_elapsed_in_flight_is_local_budget_exhaustion(monkeypatch, upstream_timeout):
    reader, http = client()
    clock = iter([1000.0, 1001.0])
    monkeypatch.setattr("app.clients.tmdb.time.monotonic", lambda: next(clock))
    if upstream_timeout:
        http.get.side_effect = requests.Timeout("timed out at local deadline")
    with bounded_tmdb_reads(deadline_at=1001.0, max_requests=5) as budget:
        with pytest.raises(TMDBReadBudgetExceeded, match="deadline"):
            reader.get("/tv/100")
        assert budget.requests == 1 and budget.exhausted == "deadline"
    http.get.assert_called_once()
