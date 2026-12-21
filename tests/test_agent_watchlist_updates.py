"""收藏排期的离线回放：重放 12 月 6 日案例中的片名、播出日期与工具调用规模。"""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from app.agent import rate_limit
from app.agent.kernel import sandbox
from app.agent.kernel.capabilities import ToolCatalog
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.ports.mediaflux_policy import MediaFluxToolRateLimiter
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.tool_calls import RUN_CODE_TOOL
from app.clients.base import MediaIdentityCandidate, MediaIdentityInventory
from app.clients.tmdb import TMDBClient, bounded_tmdb_reads
from app.discovery.calendar.service import calendar_dates
from app.discovery.providers.tmdb import TMDBProvider
from app.discovery.registry import ProviderRegistry
from app.discovery.service import DiscoveryService
from app.modules.media_server_profiles import MediaServerProfile
from app.repositories import discovery as repo
from app.sdk import watchlist
from tests.support import FakeJsonResponse, isolated_test_database
from tests.test_agent_code_sandbox import make_context

# 私有收藏编号和未导出的 TMDB 编号用测试值。保留已记录的播出进度和日期。
_CASE = (
    ("择日飞升", 1, 23, "12-05", "12-12"),
    ("沧元图", 1, 106, "12-04", "12-11"),
    ("大主宰", 1, 102, "12-04", "12-11"),
    ("凡人修仙传", 1, 203, "12-05", "12-12"),
    ("诛仙", 4, 18, "12-03", "12-10"),
    ("一斩苍穹", 1, 20, "11-30", "12-07"),
    ("师兄啊师兄", 1, 169, "11-25", None),
    ("完美世界", 1, 288, "09-24", "12-31"),
    ("牧神记", 1, 112, "12-06", "12-13"),
    ("光阴之外", 1, 51, "12-05", "12-12"),
    ("仙逆", 1, 170, "12-06", "12-13"),
)
_AT = datetime(2026, 12, 5, 16, 5, tzinfo=UTC)  # 上海已到 12 月 6 日，UTC 当天尚未结束。
_WINDOW = {"start": "2026-11-30", "end": "2026-12-06", "timezone": "Asia/Shanghai"}


def _id(index):
    return "106449" if index == 3 else str(771000 + index)


def _episode(season, episode, day):
    return {"season_number": season, "episode_number": episode, "air_date": f"2026-{day}", "name": f"第 {episode} 集"}


class ReplayTMDB:
    def __init__(self):
        self.calls = Counter()
        self.responses = {}
        self.throttled = set()
        self.throttled_seasons = set()
        self.seasons = {}
        self.season_fixtures = {}
        for index, (title, season, episode, latest, following) in enumerate(_CASE):
            self.responses[_id(index)] = {
                "id": int(_id(index)), "name": title, "first_air_date": "2020-01-01",
                "seasons": [{"season_number": season, "episode_count": 1 + bool(following)}],
                "last_episode_to_air": _episode(season, episode, latest),
                "next_episode_to_air": _episode(season, episode + 1, following) if following else None,
                "status": "Ended" if following is None else "Returning Series",
            }

    def get(self, url, **_kwargs):
        _, version, media_type, tmdb_id, *season_path = urlsplit(url).path.split("/")
        assert (version, media_type) == ("3", "tv")
        self.calls[("season" if season_path else "detail", tmdb_id)] += 1
        if tmdb_id in self.throttled or (season_path and tmdb_id in self.throttled_seasons):
            response = FakeJsonResponse({}, status_code=429)
            response.headers["Retry-After"] = "16"
            return response
        details = self.responses[tmdb_id]
        if season_path:
            season_fixture = self.season_fixtures.get((tmdb_id, int(season_path[-1])))
            if season_fixture is not None:
                return FakeJsonResponse(season_fixture)
            season = details["seasons"][0]["season_number"]
            assert season_path == ["season", str(season)]
            return FakeJsonResponse(self.seasons.get(tmdb_id, {
                "season_number": season, "episodes": [details["last_episode_to_air"],
                *([details["next_episode_to_air"]] if details["next_episode_to_air"] else [])],
            }))
        return FakeJsonResponse(details)


@pytest.fixture
def replay(monkeypatch):
    with isolated_test_database():
        def forbid_outbound(*_args, **_kwargs):
            pytest.fail("回放不允许连接外部网络")

        monkeypatch.setattr("socket.socket.connect", forbid_outbound)
        monkeypatch.setattr("socket.socket.connect_ex", forbid_outbound)
        monkeypatch.setattr("app.discovery.watchlist_reads.calendar_dates", partial(calendar_dates, _AT))
        tmdb = ReplayTMDB()
        factory = partial(TMDBClient, api_key="fixture", proxy_url="", config={}, session=tmdb)
        provider = DiscoveryService(registry=ProviderRegistry({"tmdb": TMDBProvider(factory())}))
        monkeypatch.setattr("app.discovery.service.get_discovery_service", lambda: provider)
        monkeypatch.setattr("app.discovery.watchlist_reads.TMDBClient", factory)
        monkeypatch.setattr("app.modules.episode_audit.TMDBClient", factory)
        for index in reversed(range(len(_CASE))):
            repo.add_media_watchlist("tmdb", _id(index), "tv", _CASE[index][0], "2020", "")
        try:
            yield tmdb
        finally:
            provider.shutdown()


def _assert_airing(data):
    assert data["window"] == _WINDOW
    assert data["complete"] is True
    assert data["counts"] == {"requested": 11, "verified": 11, "unresolved": 0, "pending": 0,
                              "recent_updates": 9, "latest_before_window": 2, "recent_unknown": 0}
    assert [row["title"] for row in data["items"] if row["recent_update"] is False] == ["师兄啊师兄", "完美世界"]
    for row, (_, season, episode, latest, following) in zip(data["items"], _CASE, strict=True):
        assert row["status"] == "verified" and "error" not in row and row["errors"] == {}
        assert row["latest_aired"] == _episode_for_result(season, episode, latest)
        if following is None:
            assert row["next_episode"] is None and row["coverage"]["next_episode"] == "not_listed"
        else:
            assert row["next_episode"] == _episode_for_result(season, episode + 1, following)


def _episode_for_result(season, episode, air_date):
    return {"season": season, "episode": episode, "air_date": f"2026-{air_date}", "name": f"第 {episode} 集"}


async def _run_workspace(code, owner):
    state = InMemorySessionStateStore()
    pipeline = ToolPipeline(catalog=ToolCatalog(), state_store=state, rate_limiter=MediaFluxToolRateLimiter())
    pipeline.catalog.register(sandbox.run_code_tool(pipeline))
    context = await make_context(state, owner=owner)
    result = await pipeline.execute(RUN_CODE_TOOL, {"code": code}, context=context)
    return json.loads(result.outcome.full_model_content or result.outcome.model_content)


@pytest.mark.skipif(not sandbox.sandbox_supported(), reason="需要 Linux Bubblewrap 工作区")
def test_production_scale_workspace_replay_and_resume(replay, monkeypatch, tmp_path):
    wall = [_AT.timestamp()]
    monkeypatch.setattr(rate_limit, "agent_rate_limiter", rate_limit.AgentRateLimiter(shared=True, wall_clock=lambda: wall[0]))
    monkeypatch.setattr(sandbox, "get_runtime_paths", lambda: SimpleNamespace(data_dir=tmp_path, runtime_dir=tmp_path / "runtime"))
    monkeypatch.setattr("app.services._configured_media_sources", list)  # 旧脚本仍访问，未配置媒体库。

    prior = asyncio.run(_run_workspace('''from mf import library, media, watchlist
titles = watchlist.list()["items"]
for row in watchlist.list()["items"]:
    library.search(row["title"], media_type="series")
for index in range(23):
    row = titles[index % 8]
    detail = media.detail("tmdb", "tv", row["external_id"])["item"]
    media.episodes(row["external_id"], detail["seasons"][0]["season_number"])
for row in titles[:7]:
    media.detail("tmdb", "tv", row["external_id"])
media.detail("tmdb", "tv", titles[8]["external_id"])
''', "baseline"))
    assert prior["status"] == "rate_limited"
    assert Counter(call["method"] for call in prior["data"]["sdk_calls"]) == {
        "watchlist.list": 2, "library.search": 11, "media.detail": 31, "media.episodes": 23,
    }
    assert sum(count for (kind, _), count in replay.calls.items() if kind == "detail") == 30
    assert sum(count for (kind, _), count in replay.calls.items() if kind == "season") == 23
    print("旧脚本：67 次 SDK，30 次详情 HTTP，23 次季集 HTTP，8 个作品详情身份；第 31 次详情在本地拒绝")

    def forbid_library_read():
        pytest.fail("排期不应读取或发现媒体库")

    monkeypatch.setattr("app.services._configured_media_sources", forbid_library_read)
    replay.calls.clear()
    code = '''import json
from mf import watchlist
r = watchlist.updates()
json.dump(r["data"], open("watchlist-airing.json", "w"), ensure_ascii=False)
print(json.dumps(r["data"], ensure_ascii=False))
'''
    fresh = asyncio.run(_run_workspace(code, "fresh"))
    assert [call["method"] for call in fresh["data"]["sdk_calls"]] == ["watchlist.updates"]
    _assert_airing(json.loads(fresh["data"]["stdout"]))
    assert replay.calls == {("detail", _id(i)): 1 for i in range(11)}
    print("新脚本：1 次 SDK，11 次详情 HTTP，0 次季集及媒体库查询，11 个作品各读一次")

    replay.calls.clear()
    for _ in range(22):
        assert rate_limit.consume_agent_tool("resume", "media.detail").allowed
    partial_result = asyncio.run(_run_workspace(code, "resume"))
    data = json.loads(partial_result["data"]["stdout"])
    assert data["complete"] is False and data["window"] == _WINDOW
    assert data["pause"]["reason"] == "local_rate_limit" and data["pause"]["limit"] == 30
    assert data["counts"]["verified"] == 8 and data["counts"]["recent_unknown"] == 3
    assert [row["id"] for row in data["items"][-3:]] == data["retry"]["watchlist_ids"]
    assert [row["status"] for row in data["items"][-3:]] == ["rate_limited", "pending", "pending"]
    assert replay.calls == {("detail", _id(i)): 1 for i in range(8)}
    wall[0] = data["pause"]["retry_at_epoch"]
    resume_code = '''import json
from mf import watchlist
old = json.load(open("watchlist-airing.json"))
retry = watchlist.updates(**old["retry"])
json.dump(retry["data"], open("watchlist-airing.json", "w"), ensure_ascii=False)
print(json.dumps(retry["data"], ensure_ascii=False))
'''
    continued = asyncio.run(_run_workspace(resume_code, "resume"))
    resumed = json.loads(continued["data"]["stdout"])
    assert resumed["complete"] is False and resumed["counts"]["verified"] == 1
    assert resumed["retry"]["watchlist_ids"] == data["retry"]["watchlist_ids"][1:]
    assert replay.calls == {("detail", _id(i)): 1 for i in range(9)}
    wall[0] += 120
    continued = asyncio.run(_run_workspace(resume_code, "resume"))
    resumed = json.loads(continued["data"]["stdout"])
    assert resumed["complete"] is True and resumed["window"] == _WINDOW
    assert resumed["counts"]["recent_updates"] == 2
    assert [row["id"] for row in resumed["items"]] == data["retry"]["watchlist_ids"][1:]
    assert replay.calls == {("detail", _id(i)): 1 for i in range(11)}
    print("预占 22 个原详情额度：首轮 8 次 HTTP，先恢复 1 次再恢复 2 次，3 次 SDK，旧 8 部无重读")


def test_provider_pause_retry_alias_and_pagination_are_independent(replay):
    alias = repo.add_media_watchlist("bangumi", "20000", "tv", "已确认别名", "2020", "")
    assert repo.confirm_media_external_id_if_unchanged("bangumi", "20000", "tv", _id(0), "已确认别名", "2020", None)
    unmapped = repo.add_media_watchlist("bangumi", "20001", "tv", "未匹配作品", "2020", "")
    repo.add_media_watchlist("tmdb", "19", "movie", "应排除的电影", "2020", "")
    replay.throttled.add(_id(1))
    first = watchlist.updates(limit=5)["data"]
    assert first["complete"] is False and first["has_more"] is True
    assert first["items"][0]["id"] == unmapped and first["items"][0]["recent_update"] is None
    assert first["items"][1]["id"] == alias and first["items"][1]["recent_update"] is True
    assert first["pause"] == {"reason": "provider_rate_limit", "provider": "tmdb", "retry_after_seconds": 16}
    assert replay.calls == {("detail", _id(0)): 1, ("detail", _id(1)): 1}
    replay.throttled.clear()
    recovered = watchlist.updates(**first["retry"])["data"]
    assert [row["tmdb_id"] for row in recovered["items"]] == [_id(1), _id(2)]
    assert recovered["complete"] and recovered["window"] == first["window"]
    second = watchlist.updates(**first["next"])["data"]
    assert [row["tmdb_id"] for row in second["items"]] == [_id(i) for i in range(3, 8)]
    assert replay.calls[("detail", _id(0))] == 1  # 别名与原收藏共用一次请求，续查不回读。


def test_airing_page_after_shanghai_midnight_keeps_unverified_schedule_unknown(replay, monkeypatch):
    first = watchlist.updates(limit=3)["data"]
    assert first["window"] == _WINDOW and first["has_more"] is True
    assert first["counts"]["verified"] == 3

    monkeypatch.setattr("app.discovery.watchlist_reads.calendar_dates", partial(calendar_dates, _AT + timedelta(days=1)))
    replay.responses[_id(3)].update(last_episode_to_air=_episode(1, 204, "12-07"),
                                   next_episode_to_air=_episode(1, 205, "12-14"))
    replay.responses[_id(4)].update(last_episode_to_air=_episode(4, 19, "12-07"), next_episode_to_air=None)

    second = watchlist.updates(**first["next"])["data"]
    assert second["window"] == _WINDOW
    assert [row["tmdb_id"] for row in second["items"]] == [_id(i) for i in range(3, 6)]
    assert second["counts"]["recent_unknown"] == 2
    assert [row["coverage"]["next_episode"] for row in second["items"]] == ["unknown", "unknown", "scheduled"]
    for row in second["items"][:2]:
        assert row["status"] == "partial" and row["recent_update"] is None
        assert row["coverage"]["latest_aired"] == "unknown"
        assert row["latest_aired"] is None and row["next_episode"] is None
    assert second["items"][2]["status"] == "verified"
    assert replay.calls == {("detail", _id(i)): 1 for i in range(6)}

    current = watchlist.updates(watchlist_ids=[row["id"] for row in second["items"][:2]])["data"]
    assert current["window"]["end"] == "2026-12-07" and current["complete"]
    assert current["items"][0]["next_episode"] == _episode_for_result(1, 205, "12-14")
    assert current["items"][1]["coverage"]["next_episode"] == "not_listed"


def test_unknown_date_and_wrong_identity_keep_explicit_per_item_coverage(replay):
    broken = replay.responses[_id(0)]
    del broken["last_episode_to_air"]["air_date"]
    replay.responses[_id(1)]["id"] = 9999
    replay.responses[_id(2)]["next_episode_to_air"]["air_date"] = "2026-12-02"
    data = watchlist.updates(limit=3)["data"]
    first, second, third = data["items"]
    assert data["complete"] is False and data["counts"]["recent_updates"] == 1
    assert first["status"] == "partial" and first["recent_update"] is None
    assert "latest_aired" in first["errors"] and first["coverage"]["next_episode"] == "scheduled"
    assert second["status"] == "invalid_response" and second["recent_update"] is None
    assert "不符" in second["error"] and second["coverage"]["latest_aired"] == "unknown"
    assert third["status"] == "partial" and third["recent_update"] is True
    assert "next_episode" in third["errors"]


def test_inventory_uses_one_library_snapshot_and_no_tmdb(replay, monkeypatch):
    class Library:
        def __init__(self):
            self.calls = []

        def list_media_identity_inventory(self, media_type, **_kwargs):
            self.calls.append(media_type)
            return MediaIdentityInventory([MediaIdentityCandidate(_CASE[0][0], "2020", _id(0), "tv")], total=1)

        def close(self):
            return True

    library = Library()
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [("jellyfin", "测试媒体库", "", library)])
    data = watchlist.updates(mode="inventory")["data"]
    assert data["complete"] and library.calls == ["tv"] and not replay.calls
    assert Counter(row["status"] for row in data["items"]) == {"present": 1, "missing": 10}
    assert all("error" not in row and "latest_aired" not in row for row in data["items"])


def test_missing_uses_specified_library_and_shanghai_cutoff(replay, monkeypatch):
    from app.modules.media_identity import normalize_audit_date

    utc_clock = SimpleNamespace(now=lambda: SimpleNamespace(astimezone=lambda: _AT))
    monkeypatch.setattr("app.modules.media_identity.datetime", utc_clock)
    assert normalize_audit_date() == "2026-12-05"
    calls = []

    def inventory(query, *, tmdb_id, max_episodes, library_name, settings):
        calls.append((tmdb_id, library_name, max_episodes))
        return [{"server_type": "jellyfin", "library_name": library_name, "status": "ready",
                 "selected": {"name": query, "tmdb_id": tmdb_id}, "episodes": []}]

    monkeypatch.setattr("app.modules.episode_audit.inspect_series_episode_sources", inventory)
    data = watchlist.updates(mode="missing", limit=2, library_name="动漫库")["data"]
    assert data["as_of"] == "2026-12-06"
    assert data["next"]["as_of"] == "2026-12-06" and data["next"]["library_name"] == "动漫库"
    assert sorted(calls) == [(_id(0), "动漫库", 2000), (_id(1), "动漫库", 2000)]
    assert [item["missing_sample"] for item in data["items"]] == [[{"season": 1, "episode": 23}], [{"season": 1, "episode": 106}]]
    assert watchlist.updates(watchlist_ids=[data["items"][0]["id"]], as_of=data["as_of"])["data"]["window"] == _WINDOW


@pytest.fixture
def episode_inventory(monkeypatch):
    def inspect(query, *, tmdb_id, library_name, **_kwargs):
        assert library_name == "动漫库"
        return [{"server_type": "jellyfin", "library_name": library_name, "status": "ready",
                 "selected": {"name": query, "tmdb_id": tmdb_id}, "episodes": [(1, 1)]}]

    monkeypatch.setattr("app.modules.episode_audit.inspect_series_episode_sources", inspect)


@pytest.mark.parametrize("failure", ["wrong_show", "wrong_season", "wrong_episode_season", "missing_list",
                                    "empty_list", "short_list", "missing_aired_marker"])
def test_missing_requires_the_requested_complete_tmdb_schedule(replay, episode_inventory, failure):
    tmdb_id = _id(0)
    detail = replay.responses[tmdb_id]
    detail["seasons"][0]["episode_count"] = 2
    detail["last_episode_to_air"] = _episode(1, 2, "12-05")
    season = {"season_number": 1, "episodes": [_episode(1, 1, "12-01"), _episode(1, 2, "12-05")]}
    replay.seasons[tmdb_id] = season
    if failure == "wrong_show":
        detail["id"] = 9999
    elif failure == "wrong_season":
        season["season_number"] = 2
    elif failure == "wrong_episode_season":
        season["episodes"][1]["season_number"] = 2
    elif failure == "missing_list":
        del season["episodes"]
    elif failure == "empty_list":
        season["episodes"].clear()
    elif failure == "short_list":
        season["episodes"].pop()
    else:
        season["episodes"][1] = _episode(1, 3, "12-10")

    data = watchlist.updates(mode="missing", limit=1, library_name="动漫库")["data"]
    row = data["items"][0]
    assert data["counts"]["verified"] == 0
    assert row["status"] == "inconclusive" and row["error"]
    assert row["local_episode_count"] == 1 and row["local_inventory_complete"]
    assert row["missing_count"] is None and row["missing_sample"] == []
    assert replay.calls[("season", tmdb_id)] == (0 if failure == "wrong_show" else 1)


@pytest.mark.parametrize("rate_limited_endpoint", ["detail", "season"])
def test_missing_429_stops_new_reads_and_resumes_only_the_unfinished_ids(replay, episode_inventory, rate_limited_endpoint):
    limited = replay.throttled if rate_limited_endpoint == "detail" else replay.throttled_seasons
    limited.add(_id(1))
    first = watchlist.updates(mode="missing", limit=5, library_name="动漫库")["data"]
    assert first["pause"] == {"reason": "provider_rate_limit", "provider": "tmdb", "retry_after_seconds": 16}
    assert [item["status"] for item in first["items"]] == ["updates_available", "rate_limited", "pending", "pending", "pending"]
    calls = {("detail", _id(0)): 1, ("season", _id(0)): 1, ("detail", _id(1)): 1}
    if rate_limited_endpoint == "season":
        calls[("season", _id(1))] = 1
    assert replay.calls == calls
    assert first["retry"] == {"mode": "missing", "library_name": "动漫库", "as_of": _WINDOW["end"],
                              "watchlist_ids": [item["id"] for item in first["items"][1:]]}

    limited.clear()
    resumed = watchlist.updates(**first["retry"])["data"]
    assert resumed["complete"] and resumed["retry"] is None
    for index in range(1, 5):
        for kind in ("detail", "season"):
            key = (kind, _id(index))
            calls[key] = calls.get(key, 0) + 1
    assert replay.calls == calls


def test_missing_respects_outer_request_budget(replay, episode_inventory):
    with bounded_tmdb_reads(deadline_at=monotonic() + 30, max_requests=1) as budget:
        first = watchlist.updates(mode="missing", limit=2, library_name="动漫库")["data"]
    assert first["pause"] == {"reason": "request_budget"}
    assert budget.requests == 1 and replay.calls == {("detail", _id(0)): 1}
    assert first["items"][0]["local_episode_count"] == 1
    assert first["items"][0]["missing_count"] is None
    assert first["retry"]["watchlist_ids"] == [row["id"] for row in reversed(first["items"])]
    assert watchlist.updates(**first["retry"])["data"]["complete"]


def test_missing_retry_cannot_extend_the_lifetime_of_old_season_reads(replay, episode_inventory, monkeypatch):
    from app.discovery.cache import DiscoveryCache

    now = datetime(2026, 12, 6, 23, 50)
    cache = DiscoveryCache(clock=lambda: now)
    monkeypatch.setattr("app.discovery.watchlist_reads._MISSING_CHECKPOINTS", cache)
    tmdb_id = _id(0)
    detail = replay.responses[tmdb_id]
    detail.update(seasons=[{"season_number": season, "episode_count": 1} for season in (1, 2)],
                  last_episode_to_air=_episode(2, 1, "12-06"), next_episode_to_air=None)
    for season in (1, 2):
        replay.season_fixtures[(tmdb_id, season)] = {
            "season_number": season, "episodes": [_episode(season, 1, "12-06")],
        }

    with bounded_tmdb_reads(deadline_at=monotonic() + 30, max_requests=2):
        first = watchlist.updates(mode="missing", limit=1, library_name="动漫库")["data"]
    assert first["pause"] == {"reason": "request_budget"} and first["retry"]["resume_token"]

    now += timedelta(minutes=14)
    monkeypatch.setattr("app.discovery.watchlist_reads.calendar_dates", partial(calendar_dates, _AT + timedelta(days=1)))
    replay.throttled.add(tmdb_id)
    throttled = watchlist.updates(**first["retry"])["data"]
    assert throttled["pause"]["reason"] == "provider_rate_limit" and throttled["retry"]["resume_token"]

    now += timedelta(minutes=2)
    replay.calls.clear()
    replay.throttled.clear()
    # 季目录和最近已播的标记没变，但来源更正了较早季的播出日。
    replay.season_fixtures[(tmdb_id, 1)]["episodes"] = [_episode(1, 1, "12-07")]
    resumed = watchlist.updates(**throttled["retry"])["data"]
    assert resumed["complete"] and resumed["as_of"] == first["as_of"] == "2026-12-06"
    assert resumed["items"][0]["expected_aired"] == 1
    assert replay.calls == {("detail", tmdb_id): 1, ("season", tmdb_id): 2}


def test_missing_round_robin_and_resumes_after_the_last_verified_season(replay, episode_inventory, monkeypatch):
    now = 100.0
    requests = []
    get = replay.get
    long_id, short_id = _id(0), _id(1)
    detail = replay.responses[long_id]
    detail["seasons"] = [{"season_number": season, "episode_count": 1} for season in range(1, 13)]
    detail["last_episode_to_air"] = _episode(12, 1, "12-05")
    detail["next_episode_to_air"] = None
    for season in range(1, 13):
        replay.season_fixtures[(long_id, season)] = {
            "season_number": season, "episodes": [_episode(season, 1, "12-05")],
        }

    def slow_get(url, *, timeout, **kwargs):
        nonlocal now
        now += min(3.0, timeout)
        requests.append(urlsplit(url).path)
        return get(url, timeout=timeout, **kwargs)

    monkeypatch.setattr(replay, "get", slow_get)
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("app.clients.tmdb.time", clock)
    monkeypatch.setattr("app.modules.episode_audit.time", clock)

    first = watchlist.updates(mode="missing", limit=2, library_name="动漫库")["data"]
    assert [row["status"] for row in first["items"]] == ["request_budget", "updates_available"]
    assert first["pause"] == {"reason": "request_budget"}
    assert first["items"][0]["missing_count"] is None
    assert first["retry"]["watchlist_ids"] == [first["items"][0]["id"]] and first["retry"]["resume_token"]
    assert requests[:4] == [f"/3/tv/{long_id}", f"/3/tv/{long_id}/season/1",
                            f"/3/tv/{short_id}", f"/3/tv/{short_id}/season/1"]
    assert len(requests) == 10

    requests.clear()
    resumed = watchlist.updates(**first["retry"])["data"]
    assert resumed["complete"] and resumed["retry"] is None
    assert (resumed["items"][0]["expected_aired"], resumed["items"][0]["missing_count"]) == (12, 11)
    assert requests == [f"/3/tv/{long_id}"] + [f"/3/tv/{long_id}/season/{season}" for season in range(7, 13)]

    with bounded_tmdb_reads(deadline_at=now + 30, max_requests=2) as budget:
        capped = watchlist.updates(mode="missing", limit=2, library_name="动漫库")["data"]
    assert budget.requests == 2 and capped["pause"] == {"reason": "request_budget"}
    assert capped["retry"]["watchlist_ids"] == [row["id"] for row in reversed(capped["items"])]
    assert capped["retry"]["resume_token"]

    # An unchanged season manifest on a different metadata server cannot vouch for prior reads.
    from app import config

    get_many = config.get_many
    with monkeypatch.context() as switch:
        switch.setattr(config, "get_many", lambda keys: {**get_many(keys), "TMDB_API_URL": "https://new.invalid/3"})
        requests.clear()
        with bounded_tmdb_reads(deadline_at=now + 20, max_requests=2):
            switched = watchlist.updates(**first["retry"])["data"]
        assert switched["pause"] == {"reason": "request_budget"}
        assert requests == [f"/3/tv/{long_id}", f"/3/tv/{long_id}/season/1"]

    # Same token, but the authoritative season manifest no longer matches the saved facts.
    requests.clear()
    detail["seasons"][0]["episode_count"] = 2
    replay.season_fixtures[(long_id, 1)]["episodes"].append(_episode(1, 2, "12-05"))
    changed = watchlist.updates(**first["retry"])["data"]
    assert changed["pause"] == {"reason": "request_budget"} and changed["items"][0]["missing_count"] is None
    assert requests[:2] == [f"/3/tv/{long_id}", f"/3/tv/{long_id}/season/1"]
    final = watchlist.updates(**changed["retry"])["data"]
    assert final["complete"] and final["items"][0]["missing_count"] == 12


@pytest.mark.skipif(not sandbox.sandbox_supported(), reason="需要 Linux Bubblewrap 工作区")
def test_workspace_missing_resumes_the_saved_season_checkpoint(replay, episode_inventory, monkeypatch, tmp_path):
    from app.discovery.cache import DiscoveryCache

    now = 100.0
    requests = []
    get = replay.get
    tmdb_id = _id(0)
    detail = replay.responses[tmdb_id]
    detail["seasons"] = [{"season_number": season, "episode_count": 1} for season in (1, 2)]
    detail["last_episode_to_air"] = _episode(2, 1, "12-05")
    detail["next_episode_to_air"] = None
    for season in (1, 2):
        replay.season_fixtures[(tmdb_id, season)] = {
            "season_number": season, "episodes": [_episode(season, 1, "12-05")],
        }

    def slow_get(url, *, timeout, **kwargs):
        nonlocal now
        now += min(1.0, timeout)
        requests.append(urlsplit(url).path)
        return get(url, timeout=timeout, **kwargs)

    monkeypatch.setattr(replay, "get", slow_get)
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("app.clients.tmdb.time", clock)
    monkeypatch.setattr("app.modules.episode_audit.time", clock)
    monkeypatch.setattr("app.modules.episode_audit._DEADLINE_SECONDS", 2.5)
    monkeypatch.setattr(rate_limit, "agent_rate_limiter", rate_limit.AgentRateLimiter(shared=True))
    monkeypatch.setattr(sandbox, "get_runtime_paths", lambda: SimpleNamespace(data_dir=tmp_path, runtime_dir=tmp_path / "runtime"))

    first = asyncio.run(_run_workspace('''import json
from mf import watchlist
r = watchlist.updates(mode="missing", limit=1, library_name="动漫库")["data"]
json.dump(r["retry"], open("missing-retry.json", "w"))
print(json.dumps({"status": r["items"][0]["status"], "retry": r["retry"]}))
''', "watchlist-missing-resume"))
    first_report = json.loads(first["data"]["stdout"])
    assert first_report["status"] == "request_budget" and first_report["retry"]["resume_token"]
    assert requests == [f"/3/tv/{tmdb_id}", f"/3/tv/{tmdb_id}/season/1", f"/3/tv/{tmdb_id}/season/2"]

    # A new cache instance and tool context still read the saved SQLite facts.
    monkeypatch.setattr("app.discovery.watchlist_reads._MISSING_CHECKPOINTS", DiscoveryCache())
    requests.clear()
    last = asyncio.run(_run_workspace('''import json
from mf import watchlist
r = watchlist.updates(**json.load(open("missing-retry.json")))["data"]
print(json.dumps({"complete": r["complete"], "missing_count": r["items"][0]["missing_count"]}))
''', "watchlist-missing-resume"))
    assert json.loads(last["data"]["stdout"]) == {"complete": True, "missing_count": 1}
    assert requests == [f"/3/tv/{tmdb_id}", f"/3/tv/{tmdb_id}/season/2"]


def test_inventory_disconnect_retries_only_unresolved_collection_ids(replay, monkeypatch):
    class Library:
        def __init__(self, index, *, interrupted=False):
            self.index = index
            self.interrupted = interrupted

        def list_media_identity_inventory(self, media_type, **_kwargs):
            assert media_type == "tv"
            if self.interrupted:
                raise OSError("fixture connection closed")
            candidate = MediaIdentityCandidate(_CASE[self.index][0], "2020", _id(self.index), "tv")
            return MediaIdentityInventory([candidate], total=1)

        def close(self):
            return True

    steady, intermittent = Library(0), Library(1, interrupted=True)
    monkeypatch.setattr("app.services._configured_media_sources",
                        lambda: [("jellyfin", "测试媒体库", "", steady), ("emby", "临时断连", "", intermittent)])
    data = watchlist.updates(mode="inventory", limit=2)["data"]
    stable, unknown = data["items"]
    assert stable["status"] == "present" and unknown["status"] == "indeterminate"
    assert data["retry"] == {"mode": "inventory", "watchlist_ids": [unknown["id"]]}
    intermittent.interrupted = False
    resumed = watchlist.updates(**data["retry"])["data"]
    assert resumed["complete"] and [row["status"] for row in resumed["items"]] == ["present"]


@pytest.mark.parametrize("reachable_library, emby_state", [(False, "offline"), (True, "offline"), (True, "ambiguous")],
                         ids=["library_only_on_offline_server", "partial_episode_inventory", "duplicate_library_names"])
def test_named_library_missing_check_keeps_uncertain_inventory_unconfirmed(replay, monkeypatch, reachable_library, emby_state):
    tmdb_id = _id(0)
    title = _CASE[0][0]
    replay.responses[tmdb_id]["seasons"][0]["episode_count"] = 3
    replay.seasons[tmdb_id] = {"season_number": 1, "episodes": [
        _episode(1, 22, "11-28"), replay.responses[tmdb_id]["last_episode_to_air"],
        replay.responses[tmdb_id]["next_episode_to_air"],
    ]}
    profiles = [MediaServerProfile(f"configured:{server}", server, server, f"http://{server}.invalid",
                                   "fixture", True, "viewer") for server in ("jellyfin", "emby")]
    monkeypatch.setattr("app.services.list_configured_profiles", lambda **_kwargs: profiles)
    episode_reads = []

    def get(_session, url, **kwargs):
        parsed = urlsplit(url)
        server = parsed.netloc.removesuffix(".invalid")
        assert server in {"jellyfin", "emby"}
        if server == "emby" and emby_state == "offline":
            return FakeJsonResponse({}, status_code=503)
        if parsed.path == "/System/Info/Public":
            return FakeJsonResponse({"ProductName": "Emby", "Version": "4.9"})
        if parsed.path.startswith("/Library/VirtualFolders"):
            folders = [{"ItemId": f"{server}-library", "Name": "动漫库", "CollectionType": "tvshows"}]
            if server == "jellyfin" and not reachable_library:
                folders[0]["Name"] = "其他媒体"
            if server == "emby" and emby_state == "ambiguous":
                folders.append({**folders[0], "ItemId": "emby-second-library"})
            return FakeJsonResponse({"Items": folders} if server == "emby" else folders)
        assert parsed.path == "/Users/viewer/Items"
        params = kwargs["params"]
        if params["IncludeItemTypes"] == "Series":
            assert params["ParentId"] == f"{server}-library"
            rows = [{"Id": f"{server}-series", "Name": title, "ProductionYear": 2020,
                     "ProviderIds": {"Tmdb": tmdb_id}}]
        else:
            assert params["IncludeItemTypes"] == "Episode" and params["ParentId"] == f"{server}-series"
            episode_reads.append(server)
            numbers = [22, 23] if server == "emby" else [22]
            rows = [{"Id": f"{server}-episode-{number}", "ParentIndexNumber": 1, "IndexNumber": number}
                    for number in numbers]
        return FakeJsonResponse({"Items": rows, "TotalRecordCount": len(rows)})

    monkeypatch.setattr(requests.Session, "get", get)
    first = watchlist.updates(mode="missing", limit=1, library_name="动漫库")["data"]
    row, = first["items"]
    assert row["title"] == title
    assert {source["server_type"]: source["status"] for source in row["sources"]} == {
        "jellyfin": "ready" if reachable_library else "library_not_found",
        "emby": "unavailable" if emby_state == "offline" else "library_ambiguous",
    }
    assert row["local_episode_count"] == (1 if reachable_library else None)
    assert row["local_inventory_complete"] is False
    assert row["missing_count"] is None and row["missing_sample"] == []
    retry = {"mode": "missing", "as_of": _WINDOW["end"], "library_name": "动漫库", "watchlist_ids": [row["id"]]}
    if emby_state == "offline":
        assert row["status"] == ("inconclusive" if reachable_library else "unavailable")
        if reachable_library:
            assert first["retry"]["resume_token"]
            retry["resume_token"] = first["retry"]["resume_token"]
        assert first["retry"] == retry and "暂不可用" in row["error"]
    else:
        assert row["status"] == "inconclusive" and first["retry"] is None

    episode_reads.clear()
    emby_state = "ready"
    resumed = (watchlist.updates(**first["retry"]) if first["retry"] else watchlist.updates(
        mode="missing", as_of=_WINDOW["end"], library_name="动漫库", watchlist_ids=[row["id"]],
    ))["data"]
    result, = resumed["items"]
    assert result["id"] == row["id"] and result["status"] == "up_to_date"
    assert result["local_inventory_complete"] is True and result["local_episode_count"] == 2
    assert result["expected_aired"] == 2 and result["missing_count"] == 0
    assert "error" not in result and resumed["complete"] is True and resumed["retry"] is None
    assert sorted(episode_reads) == (["emby", "jellyfin"] if reachable_library else ["emby"])

    absent = watchlist.updates(mode="missing", as_of=_WINDOW["end"], library_name="从未建立的库",
                               watchlist_ids=[row["id"]])["data"]
    assert absent["items"][0]["status"] == "not_found" and absent["retry"] is None
