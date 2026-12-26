"""个人追更日历的单剧排期与库存。上游查询均使用隔离回放。"""
from __future__ import annotations

import json
from datetime import date, datetime
from time import monotonic
from unittest.mock import Mock

import pytest
import requests

from app.clients.jellyfin import JellyfinClient
from app.clients.tmdb import TMDBClient, bounded_tmdb_reads
from app.modules import subscription_schedule as schedule

TMDB_ID = "12345"
START = date(2026, 12, 28)
END = date(2027, 1, 3)


def episode(season, number, day, *, name="", tmdb_id=TMDB_ID, episode_id=None):
    row = {"season_number": season, "episode_number": number, "air_date": day,
           "show_id": int(tmdb_id), "name": name}
    if episode_id is not None:
        row["id"] = episode_id
    return row


def season(season_number, *episodes, **fields):
    return {"season_number": season_number, "episodes": list(episodes), **fields}


def summary(season_number, count, first_air=None, **fields):
    return {"season_number": season_number, "episode_count": count, "air_date": first_air, **fields}


class TmdbReplay:
    def __init__(self):
        self.detail = {"id": int(TMDB_ID), "name": "年末剧集", "status": "Returning Series",
                       "poster_path": "/sample-poster.jpg", "seasons": []}
        self.seasons = {}
        self.calls = []
        self.timeout_values = []
        self.session = Mock(spec=requests.Session)
        self.session.get.side_effect = self.get

    def client(self, **options):
        return TMDBClient(
            api_key="offline-fixture", base_url="https://tmdb.invalid/3", proxy_url="",
            session=self.session, **options,
        )

    def get(self, url, *, params, timeout, allow_redirects):
        assert url.startswith(f"https://tmdb.invalid/3/tv/{TMDB_ID}")
        assert params["api_key"] == "offline-fixture"
        assert allow_redirects is False
        self.timeout_values.append(timeout)
        suffix = url.removeprefix(f"https://tmdb.invalid/3/tv/{TMDB_ID}")
        if suffix:
            number = int(suffix.removeprefix("/season/"))
            self.calls.append(number)
            payload = self.seasons[number]
        else:
            self.calls.append("detail")
            payload = self.detail
        if isinstance(payload, Exception):
            raise payload
        code, body = payload if isinstance(payload, tuple) else (200, payload)
        response = requests.Response()
        response.status_code = code
        response.url = url + "?api_key=fixture-secret"
        response._content = json.dumps(body).encode()
        return response


@pytest.fixture
def tmdb(monkeypatch):
    replay = TmdbReplay()
    monkeypatch.setattr(schedule, "TMDBClient", replay.client)
    monkeypatch.setattr("app.services._configured_media_sources", list)
    return replay


def read(*, include_specials=False):
    return schedule.read_series_schedule(TMDB_ID, START, END, include_specials=include_specials)


def make_library(monkeypatch, *, kind="jellyfin", shows=(), inventory=None):
    client = JellyfinClient(f"http://{kind}.invalid", "offline-key")
    calls = []
    fixture_inventory = inventory or {}

    def request(path, params=None, *, timeout=None):
        calls.append((path, params, timeout))
        if path == "/Users":
            return [{"Id": "reader", "Policy": {"IsAdministrator": True}}]
        assert path == "/Users/reader/Items"
        assert params is not None
        if params["IncludeItemTypes"] == "Series":
            assert params["HasTmdbId"] == "true" and "SearchTerm" not in params
            assert timeout is not None and 0 < timeout <= schedule._IDENTITY_SECONDS
            return {"Items": list(shows), "TotalRecordCount": len(shows)}
        assert params["IncludeItemTypes"] == "Episode"
        payload = fixture_inventory[params["ParentId"]]
        if isinstance(payload, Exception):
            raise payload
        return {"Items": payload, "TotalRecordCount": len(payload)}

    monkeypatch.setattr(client, "_request", request)
    return (kind, kind, client.url, client), calls


def media_item(item_id, tmdb_id):
    return {"Id": item_id, "Name": "同名剧集", "ProviderIds": {"Tmdb": tmdb_id}}


def library_episode(season, number, **fields):
    return {"Id": f"{season}-{number}", "ParentIndexNumber": season, "IndexNumber": number, **fields}


def test_closed_cross_year_week_keeps_same_day_and_cross_season_episodes(tmdb, monkeypatch):
    early = episode(1, 7, "2026-12-28")
    last = episode(1, 8, "2026-12-31", name="旧季结尾", episode_id=78)
    following = episode(2, 1, "2026-12-31", episode_id=89)
    tmdb.detail.update(seasons=[summary(0, 1), summary(1, 3, "2025-01-01"), summary(2, 4, "2026-12-31")],
                       last_episode_to_air=last, next_episode_to_air=following)
    tmdb.seasons.update({
        1: season(1, episode(1, 6, "2026-12-27"), early, last),
        2: season(2, following, episode(2, 2, "2026-12-31"), episode(2, 3, "2027-01-03"),
                  episode(2, 4, "2027-01-04")),
    })
    jellyfin, reads = make_library(monkeypatch, shows=[media_item("matched", TMDB_ID), media_item("other", "5678")],
                                   inventory={"matched": [library_episode(1, 7, IndexNumberEnd=8),
                                                          library_episode(0, 1),
                                                          library_episode(2, 1, IsMissing=True)]})
    emby, _ = make_library(monkeypatch, kind="emby", shows=[media_item("second", TMDB_ID)],
                           inventory={"second": [library_episode(1, 8), library_episode(2, 2)]})
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [jellyfin, emby])

    result = read()

    assert result == {
        "title": "年末剧集", "poster_key": "sample-poster.jpg", "status": "Returning Series",
        "episodes": [
            {"season": 1, "episode": 7, "name": "", "air_date": "2026-12-28"},
            {"season": 1, "episode": 8, "name": "旧季结尾", "air_date": "2026-12-31", "aired": True},
            {"season": 2, "episode": 1, "name": "", "air_date": "2026-12-31", "aired": False},
            {"season": 2, "episode": 2, "name": "", "air_date": "2026-12-31"},
            {"season": 2, "episode": 3, "name": "", "air_date": "2027-01-03"},
        ],
        "inventory": {(1, 7), (1, 8), (2, 2)}, "inventory_complete": True,
        "schedule_complete": True, "issues": [],
    }
    assert tmdb.calls == ["detail", 1, 2]
    assert all(0 < timeout <= 3 for timeout in tmdb.timeout_values)
    assert [params["ParentId"] for _, params, _ in reads if params and "ParentId" in params] == ["matched"]
    tmdb.session.close.assert_called_once()


@pytest.mark.parametrize("end", [date(2028, 2, 28), date(2028, 2, 29), date(2028, 3, 1), date(2028, 3, 2)])
def test_month_range_keeps_series_without_advertised_episodes(tmdb, end):
    tmdb.detail.update(status="In Production", poster_path="https://secret.invalid/photo.jpg")

    result = schedule.read_series_schedule("00012345", date(2028, 2, 1), end)

    assert (result["title"], result["status"], result["poster_key"]) == ("年末剧集", "In Production", "")
    assert result["episodes"] == [] and result["schedule_complete"]
    assert result["inventory"] == set() and not result["inventory_complete"]
    assert tmdb.calls == ["detail"]


@pytest.mark.parametrize("include_specials", [False, True])
def test_specials_are_consistent_between_schedule_and_verified_library(tmdb, monkeypatch, include_specials):
    tmdb.detail["seasons"] = [summary(0, 1, "2018-05-02")]
    tmdb.seasons[0] = season(0, episode(0, 3, "2027-01-03"))
    library, _ = make_library(monkeypatch, shows=[media_item("matched", TMDB_ID)],
                              inventory={"matched": [library_episode(0, 3)]})
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [library])

    result = read(include_specials=include_specials)

    assert result["inventory"] == ({(0, 3)} if include_specials else set())
    assert len(result["episodes"]) == int(include_specials)
    assert result["schedule_complete"] and result["inventory_complete"]
    assert tmdb.calls == (["detail", 0] if include_specials else ["detail"])


def test_marker_repairs_missing_date_and_missing_row_without_guessing_other_dates(tmdb):
    tmdb.detail.update(
        seasons=[summary(1, 4, "2026-10-01")],
        last_episode_to_air=episode(1, 2, "2026-12-31", episode_id=5),
        next_episode_to_air=episode(1, 3, "2027-01-02", name="预告的下一集", episode_id=6),
    )
    tmdb.seasons[1] = season(1, episode(1, 1, "2026-10-01"),
                             episode(1, 2, None, name="季表名称", episode_id=5),
                             episode(1, 4, "2027-W01-1"))

    result = read()

    assert result["episodes"] == [
        {"season": 1, "episode": 2, "air_date": "2026-12-31", "name": "季表名称", "aired": True},
        {"season": 1, "episode": 3, "air_date": "2027-01-02", "name": "预告的下一集", "aired": False},
    ]
    assert not result["schedule_complete"]
    assert "TMDB 部分分集缺少确切播出日期" in result["issues"]
    assert "TMDB 第 1 季分集清单不完整" not in result["issues"]


def test_selected_delayed_season_is_read_with_priority_even_when_new_seasons_fill_budget(tmdb):
    start, end = date(2027, 1, 1), date(2027, 1, 31)
    tmdb.detail["seasons"] = [summary(1, 2, "2026-07-04"), summary(2, 1, "2026-12-30"), *[
        summary(n, 1, f"2027-01-{n:02}") for n in range(3, 11)
    ]]
    tmdb.seasons = {n: season(n, episode(n, 1, f"2027-01-{n:02}")) for n in range(2, 11)}
    tmdb.seasons[1] = season(1, episode(1, 1, "2026-07-04"), episode(1, 2, "2027-01-02"))

    result = schedule.read_series_schedule(TMDB_ID, start, end, selected_seasons=(1,))

    assert (result["episodes"][0]["season"], result["episodes"][0]["episode"]) == (1, 2)
    assert tmdb.calls[:2] == ["detail", 1]
    assert len(tmdb.calls) == 9 and not result["schedule_complete"]


def test_conflicting_season_and_marker_ids_do_not_manufacture_aired_status(tmdb):
    tmdb.detail.update(
        seasons=[summary(1, 2, "2026-10-01", id=10), summary(2, 1, "2026-12-31", id=20)],
        last_episode_to_air=episode(1, 1, "2026-12-31", episode_id=777),
        next_episode_to_air=episode(2, 1, "2027-01-02", tmdb_id="999"),
    )
    tmdb.seasons.update({
        1: season(1, episode(1, 1, "2026-12-31", episode_id=88), episode(1, 2, "2026-12-31", tmdb_id="999"), id=10),
        2: season(2, episode(2, 1, "2027-01-02"), id=999),
    })

    result = read()

    assert result["episodes"] == [{"season": 1, "episode": 1, "air_date": "2026-12-31", "name": ""}]
    assert not result["schedule_complete"]
    assert "TMDB 分集排期与已播或下集标记不一致" in result["issues"]


def test_wrong_series_detail_cannot_replace_metadata_or_block_independent_inventory(tmdb, monkeypatch):
    tmdb.detail.update(id=999, seasons=[summary(1, 1)])
    library, _ = make_library(monkeypatch, shows=[media_item("matched", TMDB_ID)],
                              inventory={"matched": [library_episode(1, 3)]})
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [library])

    result = read()

    assert not result["title"] and not result["poster_key"] and not result["status"]
    assert result["episodes"] == [] and not result["schedule_complete"]
    assert result["inventory"] == {(1, 3)} and result["inventory_complete"]
    assert tmdb.calls == ["detail"]


def test_season_scope_reads_nearest_predecessor_new_season_and_real_marker(tmdb):
    tmdb.detail.update(
        seasons=[
            *[summary(n, 1, f"{2020+n:04}-01-01") for n in range(1, 7)],
            summary(7, 1, "2027-01-02"), summary(8, 1, "2028-01-01"),
        ],
        # 较早季仍可能在窗口更新，独立标记可把它带入实际季表核对。
        last_episode_to_air=episode(3, 1, "2026-12-31"),
    )
    for number, day in [(3, "2026-12-31"), (6, "2026-12-28"), (7, "2027-01-02")]:
        tmdb.seasons[number] = season(number, episode(number, 1, day))

    result = read()

    assert tmdb.calls == ["detail", 3, 7, 6]
    assert [item["season"] for item in result["episodes"]] == [6, 3, 7]
    assert not result["schedule_complete"]
    assert not any(issue.startswith("TMDB") for issue in result["issues"])


@pytest.mark.parametrize("other_season,complete", [
    (summary(1, 1, "2020-01-01"), False),
    (summary(3, 1, "2028-01-01"), True),
])
def test_empty_window_keeps_coverage_unknown_for_unread_past_season(tmdb, other_season, complete):
    tmdb.detail["seasons"] = [summary(2, 1, "2026-01-01"), other_season]
    tmdb.seasons[2] = season(2, episode(2, 1, "2026-01-01"))

    result = read()

    assert tmdb.calls == ["detail", 2]
    assert result["episodes"] == []
    assert result["schedule_complete"] is complete
    assert not any(issue.startswith("TMDB") for issue in result["issues"])


def test_provider_errors_keep_known_seasons_and_stop_after_rate_limit(tmdb):
    tmdb.detail.update(
        seasons=[summary(n, 1) for n in range(1, 5)],
        next_episode_to_air=episode(2, 1, "2027-01-01"),
    )
    tmdb.seasons.update({
        1: requests.Timeout("https://private.invalid/secret"),
        2: season(2, episode(2, 1, "2027-01-01")),
        3: (429, {"error": "fixture-secret"}),
    })
    # The known marker season is requested first, then the nearest undated neighbors.
    result = read()

    assert tmdb.calls == ["detail", 2, 1, 3]
    assert [item["season"] for item in result["episodes"]] == [2]
    assert not result["schedule_complete"]
    assert {
        "TMDB 其它季度是否与窗口重叠未核实", "TMDB 第 1 季读取失败", "TMDB 请求受限",
    } <= set(result["issues"])
    assert "secret" not in repr(result) and "private.invalid" not in repr(result)


def test_exhausted_read_budget_keeps_marker_and_completed_season(tmdb):
    tmdb.detail.update(seasons=[summary(1, 1, "2026-01-01"), summary(2, 2, "2027-01-01")],
                       last_episode_to_air=episode(1, 9, "2026-12-31"))
    tmdb.seasons[1] = season(1, episode(1, 9, "2026-12-31"))
    with bounded_tmdb_reads(deadline_at=monotonic() + 10, max_requests=2) as budget:
        result = read()

    assert budget.requests == 2 and tmdb.calls == ["detail", 1]
    assert result["episodes"][0]["aired"] is True
    assert not result["schedule_complete"] and "TMDB 排期读取达到预算上限" in result["issues"]


@pytest.mark.parametrize("other_server_error,unknown_number", [(False, True), (True, False)])
def test_incomplete_inventory_preserves_positives_and_never_implies_absence(
    tmdb, monkeypatch, other_server_error, unknown_number,
):
    episodes = [library_episode(1, 1)]
    if unknown_number:
        episodes.append(library_episode(None, 3))
    good, _ = make_library(monkeypatch, shows=[media_item("match", TMDB_ID)],
                           inventory={"match": episodes})
    other, _ = make_library(
        monkeypatch, kind="emby", shows=[media_item("fails", TMDB_ID)] if other_server_error else [],
        inventory={"fails": RuntimeError("https://library.invalid/private?api_key=fixture-secret")},
    )
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [good, other])

    result = read()

    assert result["inventory"] == {(1, 1)}
    assert not result["inventory_complete"]
    assert result["schedule_complete"]
    assert "secret" not in repr(result)


def test_successful_exact_empty_inventory_is_complete(tmdb, monkeypatch):
    library, _ = make_library(monkeypatch, shows=[media_item("same-title", "98765")])
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [library])

    result = read()

    assert result["inventory"] == set() and result["inventory_complete"]


def test_unknown_season_manifest_does_not_exceed_tmdb_request_limit(tmdb):
    tmdb.detail["seasons"] = [summary(n, 1) for n in range(1, 16)]
    tmdb.seasons.update({n: season(n, episode(n, 1, "2026-12-31")) for n in range(1, 16)})

    result = read()

    assert tmdb.calls == ["detail", *range(1, schedule._MAX_SEASON_READS + 1)]
    assert len(result["episodes"]) == schedule._MAX_SEASON_READS
    assert not result["schedule_complete"] and "TMDB 季度读取达到数量上限" in result["issues"]


def test_truncated_inventory_preserves_read_episodes(monkeypatch, tmdb):
    monkeypatch.setattr(schedule, "_MAX_EPISODES", 1)
    library, _ = make_library(monkeypatch, shows=[media_item("match", TMDB_ID)],
                              inventory={"match": [library_episode(1, 1), library_episode(1, 2)]})
    monkeypatch.setattr("app.services._configured_media_sources", lambda: [library])

    result = read()

    assert result["inventory"] == {(1, 1)}
    assert not result["inventory_complete"]


@pytest.mark.parametrize("tmdb_id,start,end", [
    ("https://private.invalid", START, END),
    (TMDB_ID, END, START),
    (TMDB_ID, datetime(2026, 12, 28), END),
    (TMDB_ID, date(2027, 1, 1), date(2027, 2, 1)),
])
def test_invalid_inputs_fail_before_provider_access(tmdb, tmdb_id, start, end):
    with pytest.raises(ValueError):
        schedule.read_series_schedule(tmdb_id, start, end)
    assert not tmdb.calls
