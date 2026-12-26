"""自动巡检与候选提交之间，以真实 Web、SQLite 和本地库存替身验证。"""
from __future__ import annotations

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from unittest.mock import patch

import pytest

from app import database as db, services
from app.clients.base import MediaServerClient, SeriesCandidate, SeriesEpisodeInventory, SeriesSearchResult
from app.modules import media_subscriptions
from tests import test_subscription_rss_web_admission as web


JELLYFIN = "http://test-jellyfin.invalid"
EMBY = "http://test-emby.invalid"
TITLE = "Harbor Sunset"
SUBSCRIPTIONS = "/api/subscriptions/media"
configured_media_sources = services._configured_media_sources


class PausedSource(web.Source):
    def __init__(self, *, phase="search", marker="S01E01", positions=((1, 1), (1, 2))):
        super().__init__(lambda _: [
            web.release(f"{TITLE} (2024) S{season:02d}E{episode:02d} 1080p WEB-DL", season * 100 + episode)
            for season, episode in positions
        ])
        self.phase = phase
        self.marker = marker
        self.entered = Event()
        self.resume = Event()

    async def pause(self, phase, value):
        if self.phase == phase and self.marker in value and not self.entered.is_set():
            self.entered.set()
            assert await asyncio.to_thread(self.resume.wait, 10)

    async def search(self, request):
        await self.pause("search", request.query)
        return await super().search(request)

    async def resolve(self, stored_result):
        await self.pause("resolve", stored_result.title)
        return await super().resolve(stored_result)


@pytest.fixture
def automatic(tmp_path):
    with ExitStack() as stack:
        runtime = web.Fixture(stack)
        runtime.register(777, TITLE)
        assert runtime.request("POST", "/api/config", json={
            "JELLYFIN_ENABLED": "1", "JELLYFIN_URL": JELLYFIN, "JELLYFIN_API_KEY": "fixture-jellyfin",
            "EMBY_ENABLED": "1", "EMBY_URL": EMBY, "EMBY_TOKEN": "fixture-emby",
            "QB_CATEGORY": "original",
        })["success"]
        incomplete = set()

        def match(client, tmdb_id, **_kwargs):
            return SeriesSearchResult(candidates=[SeriesCandidate("series", TITLE, "2024", str(tmdb_id))], total=1)

        def inventory(client, series_id, *, include_specials, **_kwargs):
            assert series_id == "series" and client.url in {JELLYFIN, EMBY}
            episodes = []
            for path in tmp_path.glob("S*E*.mkv"):
                match = re.fullmatch(r"S(\d+)E(\d+)", path.stem)
                assert match is not None
                season, episode = map(int, match.groups())
                if season or include_specials:
                    episodes.append((season, episode))
            return SeriesEpisodeInventory(episodes=episodes, total=len(episodes), truncated=client.url in incomplete)

        stack.enter_context(patch.object(services, "_configured_media_sources", new=configured_media_sources))
        stack.enter_context(patch.object(MediaServerClient, "find_series_candidates_by_tmdb", new=match))
        stack.enter_context(patch.object(MediaServerClient, "list_series_episode_inventory", new=inventory))
        yield runtime, incomplete


def check_during(runtime, sid, source, change):
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(runtime.client.post, f"{SUBSCRIPTIONS}/{sid}/check", headers=runtime.headers)
            try:
                assert source.entered.wait(8)
                change()
            finally:
                source.resume.set()
            return future.result(timeout=12)


def submitted_requests():
    with db.get_conn() as conn:
        return conn.execute("SELECT status FROM download_requests ORDER BY id").fetchall()


@pytest.mark.parametrize("case", ["remove-one-library", "partial-in-resolver", "new-target-after-first"])
def test_automatic_check_stops_at_changed_inventory_or_target(automatic, case):
    runtime, incomplete = automatic
    sid = runtime.subscribe(777)
    first_accepted = case == "new-target-after-first"
    source = PausedSource(
        phase="resolve" if case == "partial-in-resolver" else "search",
        marker="S01E02" if first_accepted else "S01E01",
    )

    def change():
        assert len(runtime.calls) == len(submitted_requests()) == int(first_accepted)
        if case == "remove-one-library":
            assert runtime.request("POST", "/api/config", json={"EMBY_ENABLED": "0"})["success"]
        elif case == "partial-in-resolver":
            incomplete.add(EMBY)
        else:
            assert runtime.request("POST", "/api/config", json={"QB_CATEGORY": "replacement"})["success"]

    response = check_during(runtime, sid, source, change)
    assert (response.status_code, response.json()["code"]) == (
        (409, "download_target_changed") if first_accepted else (503, "inventory_unavailable")
    )
    assert [row["status"] for row in submitted_requests()] == (["submitted"] if first_accepted else [])
    assert len(runtime.calls) == int(first_accepted)
    with db.get_conn() as conn:
        assert not conn.execute(
            "SELECT id FROM media_download_admissions WHERE status IN ('claimed','dispatching')"
        ).fetchall()
        count = conn.execute("SELECT json_extract(payload_json,'$.auto_submitted') FROM media_subscription_runs").fetchone()[0]
        assert (count or 0) == int(first_accepted)


@pytest.mark.parametrize(("phase", "present"), [("search", (1, 2)), ("resolve", (1,))])
def test_newly_present_episodes_expire_candidates_and_preserve_the_rest(automatic, tmp_path, phase, present):
    runtime, _ = automatic
    sid = runtime.subscribe(777)
    source = PausedSource(phase=phase)

    def add_files():
        for episode in present:
            (tmp_path / f"S01E{episode:02d}.mkv").write_bytes(b"fixture episode")

    inventory_loops: list[asyncio.AbstractEventLoop | None] = []
    inspect_inventory = media_subscriptions.inspect_series_episode_sources

    def read_inventory(*args, **kwargs):
        # 包括解析后、准入前的最后一次核对，远程同步 I/O 不得卡住索引器循环。
        try:
            inventory_loops.append(asyncio.get_running_loop())
        except RuntimeError:
            inventory_loops.append(None)
        return inspect_inventory(*args, **kwargs)

    with patch.object(media_subscriptions, "inspect_series_episode_sources", new=read_inventory):
        response = check_during(runtime, sid, source, add_files)
    assert inventory_loops and not any(inventory_loops)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert (result["local_count"], result["auto_submitted"]) == (len(present), 2 - len(present))
    assert not ({item["episode"] for item in result["missing"]} & set(present))
    assert result["status"] == ("missing" if present == (1,) else "satisfied")
    assert [call["source"] for call in runtime.calls] == ([web.magnet(102)] if present == (1,) else [])
    with db.get_conn() as conn:
        rows = list(conn.execute("SELECT episode,status FROM media_subscription_candidates ORDER BY episode"))
    assert [tuple(row) for row in rows] == ([(1, "expired"), (2, "submitted")] if phase == "resolve" else [(1, "expired")])


@pytest.mark.parametrize(("seasons", "include_specials"), [([1], True), ([1], False), ([0], False)])
def test_selected_season_can_include_tmdb_season_zero(automatic, tmp_path, seasons, include_specials):
    runtime, _ = automatic
    runtime.register(777, TITLE, episodes=(1,))
    runtime.details["777"]["seasons"].insert(0, {"season_number": 0, "episode_count": 1, "air_date": "2025-01-01"})
    (tmp_path / "S01E01.mkv").write_bytes(b"normal episode")
    sid = runtime.request("POST", SUBSCRIPTIONS, status=201, json={
        "tmdb_id": "777", "media_type": "tv", "action": "auto", "download_target": "qb",
        "sites": ["nyaa"], "monitor_mode": "selected", "seasons": seasons, "include_specials": include_specials,
    })["subscription"]["id"]
    source = PausedSource(phase="", positions=((0, 1),))
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        result = runtime.check(sid)
    assert result["auto_submitted"] == int(include_specials)
    assert [entry["source"] for entry in runtime.calls] == ([web.magnet(1)] if include_specials else [])
    if seasons == [0] and not include_specials:
        assert result["status"] == "inconclusive" and result["unverified_seasons"] == [0]
        assert "未启用包含 Specials" in result["summary"] and not source.queries
