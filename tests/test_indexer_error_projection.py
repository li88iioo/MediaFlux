from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app import sdk
from app.bot.handlers import _resource_search_view
from app.indexers import runtime
from app.indexers.errors import (
    BTBTLA_TAB_COVERAGE_MESSAGE,
    KPKUANG_COPY_MESSAGE,
    KPKUANG_RESOURCE_CHALLENGE_MESSAGE,
    KPKUANG_RESOURCE_POSSIBLE_CHALLENGE_MESSAGE,
    KPKUANG_RESOURCE_RESTRICTED_MESSAGE,
    KPKUANG_RESOURCE_STRUCTURE_MESSAGE,
    KPKUANG_SEARCH_CHALLENGE_MESSAGE,
    KPKUANG_SEARCH_INCONCLUSIVE_MESSAGE,
    KPKUANG_SEARCH_POSSIBLE_CHALLENGE_MESSAGE,
    KPKUANG_SEARCH_RESTRICTED_MESSAGE,
)
from app.indexers.models import AggregatedIndexerResult, IndexerCapabilities, IndexerItem, IndexerProviderError
from app.indexers.registry import IndexerRegistry
from app.indexers.service import search_payload
from app.modules.telegram_resource_search import TelegramResourceSearchStore, _search_snapshot
from app.routes import indexers_api
from tests.support import authenticated_session, fake_telebot_types
from tests.test_indexer_service import FakeAdapter


def _search_fixture(*errors: IndexerProviderError, found: bool = False):
    site_id = errors[0].site_id
    adapter = FakeAdapter(site_id)
    adapter.capabilities = IndexerCapabilities(False)
    items = [IndexerItem(site_id=site_id, site_name=adapter.site_name, title="本地夹具")] if found else []
    result = AggregatedIndexerResult(
        query="本地夹具",
        page=1,
        items=items,
        sites_attempted=(site_id,),
        sites_succeeded=(site_id,) if found else (),
        site_item_counts={site_id: len(items)},
        errors=list(errors),
        partial=True,
    )
    service = SimpleNamespace(
        registry=IndexerRegistry({site_id: adapter}), search_media=AsyncMock(return_value=result),
    )
    return service, result


@pytest.mark.parametrize(("code", "message"), [
    ("challenge_required", KPKUANG_SEARCH_CHALLENGE_MESSAGE),
    ("challenge_required", KPKUANG_RESOURCE_CHALLENGE_MESSAGE),
    ("challenge_required", KPKUANG_SEARCH_RESTRICTED_MESSAGE),
    ("challenge_required", KPKUANG_RESOURCE_RESTRICTED_MESSAGE),
    ("challenge_required", KPKUANG_SEARCH_POSSIBLE_CHALLENGE_MESSAGE),
    ("challenge_required", KPKUANG_RESOURCE_POSSIBLE_CHALLENGE_MESSAGE),
    ("invalid_response", KPKUANG_RESOURCE_STRUCTURE_MESSAGE),
    ("invalid_response", KPKUANG_COPY_MESSAGE),
    ("unavailable", KPKUANG_SEARCH_INCONCLUSIVE_MESSAGE),
])
def test_kpkuang_projects_only_the_observed_stage(code, message):
    service, result = _search_fixture(IndexerProviderError("kpkuang", code, message))
    payload = search_payload(service, result)
    status = payload["site_statuses"][0]
    assert payload["errors"] == [{"site_id": "kpkuang", "code": code, "message": message}]
    assert (status["code"], status["message"], status["retryable"]) == (code, message, code != "challenge_required")
    assert _search_snapshot(service, result)["sites"][0]["message"] == message


@pytest.mark.parametrize(("error", "excluded"), [
    (IndexerProviderError("btbtla", "timeout", BTBTLA_TAB_COVERAGE_MESSAGE), BTBTLA_TAB_COVERAGE_MESSAGE),
    (IndexerProviderError("nyaa", "coverage_limited", BTBTLA_TAB_COVERAGE_MESSAGE), BTBTLA_TAB_COVERAGE_MESSAGE),
    (IndexerProviderError("btbtla", "coverage_limited", BTBTLA_TAB_COVERAGE_MESSAGE + " cookie=private"), "Other 分栏"),
    (IndexerProviderError("kpkuang", "invalid_response", KPKUANG_RESOURCE_CHALLENGE_MESSAGE), KPKUANG_RESOURCE_CHALLENGE_MESSAGE),
    (IndexerProviderError("aipan", "coverage_limited", "cookie=private", 9, 3), "9/3"),
    (IndexerProviderError("aipan", "coverage_limited", "cookie=private", True, 9), "1/9"),
])
def test_wrong_site_code_text_or_count_uses_the_safe_fallback(error, excluded):
    service, result = _search_fixture(error)
    web = search_payload(service, result)
    telegram = _search_snapshot(service, result)
    assert web["errors"][0]["code"] == error.code
    for message in (web["errors"][0]["message"], web["site_statuses"][0]["message"], telegram["sites"][0]["message"]):
        assert message and excluded not in message and "cookie=private" not in message


@pytest.mark.parametrize(("notice", "expected"), [
    (IndexerProviderError("aipan", "coverage_limited", "cookie=private", 3, 9), "本轮已查 3/9 个作品候选"),
    (
        IndexerProviderError("aipan", "coverage_limited", "cookie=private", 3),
        "本轮已查 3 个作品候选，上游目录不完整，候选总数未知",
    ),
    (IndexerProviderError("btbtla", "coverage_limited", BTBTLA_TAB_COVERAGE_MESSAGE), BTBTLA_TAB_COVERAGE_MESSAGE),
])
@pytest.mark.parametrize("found", [False, True])
def test_scope_and_failure_are_visible_in_web_sdk_and_telegram(monkeypatch, notice, expected, found):
    failure = IndexerProviderError(notice.site_id, "timeout", "cookie=private")
    service, result = _search_fixture(failure, notice, found=found)
    monkeypatch.setattr(indexers_api, "get_indexer_service", lambda: service)
    monkeypatch.setattr(runtime, "get_indexer_service", lambda: service)
    monkeypatch.setattr(runtime, "run_indexer_awaitable_sync", lambda awaitable, **_: asyncio.run(awaitable))

    request = Request({"type": "http", "headers": [], "session": authenticated_session()})
    response = asyncio.run(indexers_api.search_media(request, {"title": result.query, "sites": [notice.site_id]}))
    assert response.status_code == 200
    web = json.loads(bytes(response.body))
    sdk_result = sdk.resources.search(result.query, sites=[notice.site_id])

    for payload in (web, sdk_result):
        error, coverage = payload["errors"]
        assert error["code"] == "timeout" and expected not in error["message"]
        assert coverage["code"] == "coverage_limited" and expected in coverage["message"]
        status = payload["site_statuses"][0]
        assert status["status"] == ("partial" if found else "error")
        assert status["code"] == "timeout" and status["retryable"] is True
        assert "响应超时" in status["message"] and expected in status["message"]
        assert ("已保留取得的资源" in status["message"]) == found
        assert "cookie=private" not in str(payload)

    snapshot = _search_snapshot(service, result)
    store = TelegramResourceSearchStore()
    session_id = store.create_session(
        chat_id="100", user_id="9", query=snapshot["query"], items=snapshot["items"], sites=snapshot["sites"],
    )
    text, _ = _resource_search_view(fake_telebot_types(), session_id, chat_id="100", user_id="9", store=store)
    assert "响应超时" in text and expected in text
    assert "已保留" not in text and "cookie=private" not in text
