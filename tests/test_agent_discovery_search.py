"""公网搜索/详情通过普通 SDK 复用真实业务服务；不依赖旧工具投影。"""
from __future__ import annotations

from tests.support import seed_external_mapping
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from app import sdk
from app.clients.tmdb import TMDBClient
from app.discovery.models import DiscoveryPage, MediaCard, ProviderTimeout
from app.discovery.providers.tmdb import TMDBProvider
from app.discovery.registry import ProviderRegistry
from app.discovery.search import DiscoverySearchService, TMDBSearchProvider
from app.discovery.service import DiscoveryService
from tests.support import FakeHttpSession, FakeJsonResponse, isolated_test_database


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("DISCOVERY_ENABLED", "1")
    monkeypatch.setenv("DISCOVERY_DOUBAN_ENABLED", "1")


def card(number=1, **values):
    fields: dict[str, Any] = {"provider": "tmdb", "external_id": str(number), "media_type": "movie",
                              "title": "影片", "year": "2026", **values}
    return MediaCard(**fields)


@pytest.mark.parametrize("arguments", [
    {"query": ""}, {"query": "x\ny"}, {"query": 42}, {"query": "x", "page": True},
    {"query": "x", "page": 101}, {"query": "x", "providers": []},
    {"query": "x", "providers": "tmdb"}, {"query": "x", "providers": [1]},
    {"query": "x", "providers": ["unknown"]}, {"query": "x", "year": "1899"},
    {"query": "x", "media_type": "all"}, {"query": "x" * 120, "region": "日本"},
    {"query": "x", "genre": "\0"},
])
def test_search_rejects_invalid_constraints_before_provider(enabled, arguments):
    provider = SimpleNamespace(search=Mock(return_value=([], False)))
    service = DiscoverySearchService(providers={"tmdb": provider})
    try:
        with patch("app.discovery.search.get_discovery_search_service", return_value=service), pytest.raises(ValueError):
            sdk.media.search(**arguments)
        provider.search.assert_not_called()
    finally:
        service.shutdown()


@pytest.mark.parametrize("method,args,kwargs", [
    ("search", ("x",), {}),
    ("detail", ("tmdb", "tv", "1"), {}),
    ("catalog", ("tmdb", "discover", "movie"), {}),
    ("catalog", ("tmdb", "discover", "movie"), {"limit": 2}),
    ("catalog", ("bangumi", "calendar", "tv"), {}),
    ("calendar", (), {}),
])
def test_hidden_discovery_page_keeps_shared_metadata_queries_available(monkeypatch, method, args, kwargs):
    monkeypatch.setenv("DISCOVERY_ENABLED", "0")
    provider = SimpleNamespace(search=Mock(return_value=([card()], False)))
    search = DiscoverySearchService(providers={"tmdb": provider})
    metadata = Mock(spec=DiscoveryService)
    expected = card(provider="bangumi" if args and args[0] == "bangumi" else "tmdb")
    metadata.list_items.return_value = DiscoveryPage(items=(expected,))
    metadata.describe_media.return_value = expected.to_dict()
    calendar = SimpleNamespace(providers={"tencent": object()}, get_week=Mock(return_value={"days": [{"items": [{"title": "影片"}]}]}))
    try:
        with isolated_test_database(), patch("app.discovery.search.get_discovery_search_service", return_value=search), patch(
            "app.discovery.service.get_discovery_service", return_value=metadata
        ), patch("app.discovery.calendar.service.get_calendar_service", return_value=calendar):
            result = getattr(sdk.media, method)(*args, **kwargs)
        if method == "detail":
            assert result["item"] == expected.to_dict()
            metadata.describe_media.assert_called_once_with(*args)
        elif method == "calendar":
            assert result["days"][0]["items"][0]["title"] == "影片"
            calendar.get_week.assert_called_once_with(force=False, source=None, wait_sources=("tencent",), cancelled=None)
        else:
            assert [item["external_id"] for item in result["items"]] == ["1"]
            if method == "search":
                provider.search.assert_called_once_with("x", 1)
            else:
                assert metadata.list_items.call_count == 1
                assert metadata.list_items.call_args.args[:3] == args
    finally:
        search.shutdown()


@pytest.mark.parametrize("arguments,query,ids", [
    ({"media_type": "tv", "year": "2026"}, "沙丘2", ["2"]),
    ({"year": "2026"}, "沙丘2", ["1", "2"]),
    ({"region": "日本", "genre": "动画"}, "沙丘2 日本 动画", ["1", "2", "3"]),
])
def test_search_filters_keep_title_and_actual_provider_page(enabled, arguments, query, ids):
    provider = SimpleNamespace(search=Mock(return_value=(
        [card(), card(2, media_type="tv"), card(3, media_type="tv", year="2025")], True)))
    service = DiscoverySearchService(providers={"tmdb": provider})
    try:
        with isolated_test_database(), patch("app.discovery.search.get_discovery_search_service", return_value=service):
            result = sdk.media.search(" 沙丘２ ", providers=["TMDB", "tmdb"], **arguments)
        provider.search.assert_called_once_with(query, 1)
        assert [item["external_id"] for item in result["items"]] == ids
        assert result["has_more"] is True and result["providers_succeeded"] == ("tmdb",)
    finally:
        service.shutdown()


@pytest.mark.parametrize("cards,failed,status", [
    ([card()], False, "success"), ([], False, "empty"), ([card()], True, "partial"), ([], True, "unavailable"),
])
def test_search_partial_empty_and_failure_are_distinct(enabled, cards, failed, status):
    providers = {"tmdb": SimpleNamespace(search=Mock(return_value=(cards, False)))}
    if failed:
        providers["douban"] = SimpleNamespace(search=Mock(side_effect=ProviderTimeout("token=private")))
        if not cards:
            providers["tmdb"].search.side_effect = ProviderTimeout("token=private")
    service = DiscoverySearchService(providers=providers)
    try:
        with isolated_test_database(), patch("app.discovery.search.get_discovery_search_service", return_value=service):
            result = sdk.media.search("作品")
        assert result["status"] == status
        assert result["ok"] is (status != "unavailable")
        assert result["partial"] is (status == "partial")
        assert "private" not in str(result)
    finally:
        service.shutdown()


def test_search_wait_is_cancelled_without_closing_inflight_provider(enabled):
    entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
    def search(*_):
        entered.set()
        assert release.wait(3)
        return [], False
    provider = SimpleNamespace(search=search, close=Mock())
    service = DiscoverySearchService(providers={"tmdb": provider})
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(service.search, "作品", cancelled=cancelled.is_set)
            assert entered.wait(2)
            cancelled.set()
            with pytest.raises(RuntimeError, match="取消"):
                future.result(timeout=1)
            assert service.shutdown() is False
            provider.close.assert_not_called()
            release.set()
    finally:
        release.set()
        service.shutdown()


class AgentDiscoveryIdentityRegressionTests(unittest.TestCase):
    # 数据库隔离套件直接引用该行为节点，保留名称；执行链已改为 SDK。
    def test_tmdb_agent_search_keeps_chinese_query_on_single_http_request(self):
        http = FakeHttpSession([FakeJsonResponse({"results": [
            {"id": 75787, "media_type": "tv", "name": "狐妖小红娘", "first_air_date": "2015-06-25"},
            {"id": 205599, "media_type": "tv", "name": "狐妖小红娘月红篇", "first_air_date": "2024-05-23"},
        ], "total_pages": 1})])
        client = TMDBClient(api_key="test-key", proxy_url="", base_url="https://tmdb.invalid/3", session=http)
        service = DiscoverySearchService(providers={"tmdb": TMDBSearchProvider(client=client)})
        try:
            with isolated_test_database(), patch("app.config.get_bool", return_value=True), patch(
                "app.discovery.search.get_discovery_search_service", return_value=service
            ):
                result = sdk.media.search("狐妖小红娘", media_type="tv", year="2015", providers=["tmdb"])
            self.assertEqual(len(http.calls), 1)
            self.assertEqual(http.calls[0][2]["params"]["query"], "狐妖小红娘")
            self.assertEqual([item["external_id"] for item in result["items"]], ["75787"])
        finally:
            service.shutdown()


@pytest.mark.parametrize("provider", ["tmdb", "douban", "bangumi"])
def test_detail_preserves_identity_unknown_counts_and_confirmation(enabled, provider):
    with isolated_test_database():
        item = card(42, provider=provider, media_type="tv")
        adapter = Mock(get_detail=Mock(return_value=item))
        service = DiscoveryService(registry=ProviderRegistry({provider: adapter}))
        try:
            with patch("app.discovery.service.get_discovery_service", return_value=service):
                for confirmed in (False, True):
                    seed_external_mapping(provider, "42", "tv", "4242", confirmed=confirmed)
                    result = sdk.media.detail(provider, "tv", "42")["item"]
                    assert result["external_id"] == "42" and result["stable_id"] == f"{provider}:tv:42"
                    assert result["mapping_confirmed"] is (provider == "tmdb" or confirmed)
                    assert result["tmdb_id"] == ("4242" if provider != "tmdb" and confirmed else item.tmdb_id)
                    assert result["number_of_seasons"] is None and result["number_of_episodes"] is None and result["seasons"] is None
                    assert result["credits_state"] == "not_queried"
        finally:
            service.shutdown()


def test_search_carries_only_confirmed_mapping_without_changing_source_cards(enabled):

    with isolated_test_database():
        items = [card(42, provider="douban"), card(43, provider="douban")]
        seed_external_mapping("douban", "42", "movie", "4242", confirmed=True)
        seed_external_mapping("douban", "43", "movie", "4343", confirmed=False)
        provider = SimpleNamespace(search=Mock(return_value=(items, False)))
        service = DiscoverySearchService(providers={"douban": provider})
        try:
            with patch("app.discovery.search.get_discovery_search_service", return_value=service):
                result = sdk.media.search("影片", providers=["douban"])
            assert [(item["external_id"], item["tmdb_id"]) for item in result["items"]] == [("42", "4242"), ("43", "")]
            assert all(item.tmdb_id == "" for item in items)
            assert result["status"] == "success" and result["errors"] == ()
        finally:
            service.shutdown()


def test_detail_keeps_specials_and_full_source_counts_without_mutation(enabled):
    item = TMDBProvider._card({"id": 75787, "name": "作品", "number_of_seasons": 1, "number_of_episodes": 183,
                              "seasons": [{"season_number": 0, "name": "特别篇", "episode_count": 29},
                                          {"season_number": 1, "name": "全集", "episode_count": 183}]}, "tv")
    with isolated_test_database():
        adapter = Mock(get_detail=Mock(return_value=item))
        service = DiscoveryService(registry=ProviderRegistry({"tmdb": adapter}))
        try:
            with patch("app.discovery.service.get_discovery_service", return_value=service):
                result = sdk.media.detail("tmdb", "tv", "75787")["item"]
            assert result["number_of_seasons"] == 1 and result["number_of_episodes"] == 183
            assert [(s["season_number"], s["episode_count"]) for s in result["seasons"]] == [(0, 29), (1, 183)]
            assert item is not None and item.seasons is not None and item.seasons[0]["name"] == "特别篇"
            adapter.get_detail.return_value = None
            assert service.describe_media("tmdb", "tv", "1") is None
            adapter.get_detail.side_effect = ProviderTimeout("超时")
            with pytest.raises(ProviderTimeout):
                service.describe_media("tmdb", "tv", "1")
        finally:
            service.shutdown()
