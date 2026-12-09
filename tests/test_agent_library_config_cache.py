"""搜索与剧集审计共用真实配置发布，仅替换媒体服务器和 TMDB 的 HTTP 响应。"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from fastapi.testclient import TestClient

from app import config, sdk, services
from app.agent.kernel.bootstrap import get_agent_kernel_runtime, invalidate_agent_kernel_runtime
from app.main import create_app
from app.modules import episode_audit
from tests.support import initialized_web_runtime

OLD_LIBRARY, NEW_LIBRARY = "library-before.invalid", "library-after.invalid"
OLD_TMDB, NEW_TMDB = "metadata-before.invalid", "metadata-after.invalid"
OLD_CONFIG = {
    "JELLYFIN_ENABLED": "1", "JELLYFIN_URL": f"http://{OLD_LIBRARY}", "JELLYFIN_API_KEY": "audit-j-one",
    "JELLYFIN_USER_ID": "account-one", "EMBY_ENABLED": "0", "EMBY_URL": "http://emby-before.invalid",
    "EMBY_TOKEN": "audit-e-one", "EMBY_USER_ID": "emby-account-one",
    "TMDB_API_KEY": "audit-tmdb-one", "TMDB_API_URL": f"http://{OLD_TMDB}/3", "PROXY_URL": "",
}
CHANGES = {"EMBY_ENABLED": "1", "EMBY_URL": "http://emby-after.invalid", "EMBY_TOKEN": "audit-e-two",
           "EMBY_USER_ID": "emby-account-two", "JELLYFIN_ENABLED": "0", "JELLYFIN_URL": f"http://{NEW_LIBRARY}",
           "JELLYFIN_API_KEY": "audit-j-two", "JELLYFIN_USER_ID": "account-two", "TMDB_API_KEY": "audit-tmdb-two",
           "TMDB_API_URL": f"http://{NEW_TMDB}/3", "PROXY_URL": "http://proxy.invalid:3128"}
METADATA_KEYS = {"TMDB_API_KEY", "TMDB_API_URL", "PROXY_URL"}
SERIES_NAME = "Cache Audit Show"


class HTTPReplay:
    def __init__(self):
        self.reads = []
        self.gates = {}

    def gate(self, action, host):
        pair = threading.Event(), threading.Event()
        self.gates[action, host] = pair
        return pair

    def record(self, action, host, identity=""):
        self.reads.append((action, host, identity))
        gate = self.gates.get((action, host))
        if gate is not None:
            started, release = gate
            started.set()
            assert release.wait(6), (action, host)

    def payload(self, parsed, params, options):
        host, path = parsed.hostname, parsed.path
        if host in {OLD_TMDB, NEW_TMDB}:
            assert params["api_key"][0] in {"audit-tmdb-one", "audit-tmdb-two"}
            if "proxy.invalid" in str(options.get("proxies")):
                self.record("proxy", host)
            count = 3 if host == NEW_TMDB else 2
            if path == "/3/tv/12345":
                self.record("tmdb_detail", host, params["api_key"][0])
                return {"id": 12345, "name": SERIES_NAME, "first_air_date": "2026-01-01",
                        "seasons": [{"season_number": 1, "episode_count": count}]}
            assert path == "/3/tv/12345/season/1", path
            self.record("tmdb_season", host)
            return {"season_number": 1, "episodes": [{"episode_number": n, "air_date": "2026-07-01"}
                                                     for n in range(1, count + 1)]}
        assert host in {OLD_LIBRARY, NEW_LIBRARY, "emby-before.invalid", "emby-after.invalid"}, host
        if path == "/System/Info/Public":
            return {"ProductName": "Emby", "ServerName": "Emby offline", "Version": "4.9.0"}
        user = re.fullmatch(r"/Users/([\w-]+)/Items", path)
        assert user, path
        item_type = params["IncludeItemTypes"][0]
        if item_type == "Movie":
            self.record("search", host, user[1])
            items = [{"Id": f"movie-{host}", "Name": f"{host}/{user[1]}", "Type": "Movie", "ProductionYear": 2026}]
        elif item_type == "Series":
            assert params["SearchTerm"] == [SERIES_NAME]
            self.record("candidate", host, user[1])
            items = [{"Id": "fixture-series", "Name": SERIES_NAME, "ProductionYear": 2026,
                      "Type": "Series", "ProviderIds": {"Tmdb": "12345"}}]
        else:
            assert item_type == "Episode" and params["ParentId"] == ["fixture-series"], params
            self.record("inventory", host, user[1])
            count = 2 if host == NEW_LIBRARY else 1
            items = [{"Id": f"episode-{n}", "IndexNumber": n, "ParentIndexNumber": 1, "Type": "Episode"}
                     for n in range(1, count + 1)]
        return {"Items": items, "TotalRecordCount": len(items)}

    def send(self, request, **options):
        parsed = urlsplit(request.url)
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = 200
        response._content = json.dumps(self.payload(parsed, parse_qs(parsed.query), options)).encode()
        return response

    def hosts(self, action):
        return [host for name, host, _ in self.reads if name == action]


def csrf(html):
    token = re.search(r'name="csrf-token" content="([^"]+)"|name="csrf_token" value="([^"]+)"', html)
    assert token is not None
    return token[1] or token[2]


@pytest.fixture
def offline(monkeypatch):
    replay = HTTPReplay()

    def send(_session, request, **options):
        return replay.send(request, **options)

    monkeypatch.setattr(requests.sessions.Session, "send", send)
    services.clear_library_search_cache()
    episode_audit.reset_episode_audit_cache_for_tests()
    try:
        with initialized_web_runtime():
            config.set_and_save({**OLD_CONFIG, "AGENT_LLM_API_URL": "http://model.invalid/v1", "AGENT_LLM_MODEL": "fixture-model"})
            with TestClient(create_app(start_background=False)) as client:
                username, password = config.web_credentials()
                response = client.post("/login", data={
                    "username": username, "password": password, "csrf_token": csrf(client.get("/login").text),
                }, follow_redirects=False)
                assert response.status_code == 302
                client.headers["X-CSRF-Token"] = csrf(client.get("/settings").text)
                yield client, replay
    finally:
        services.clear_library_search_cache()
        episode_audit.reset_episode_audit_cache_for_tests()
        invalidate_agent_kernel_runtime()


def save(web, changes):
    result = web.post("/api/config", json=changes)
    assert result.status_code == 200 and result.json()["success"], result.text
    assert config.get_many(list(changes)) == changes


def search():
    result = sdk.library.search("Known movie", media_type="movie", limit=8)
    assert result["status"] in {"success", "not_configured"}, result
    return {row["server_type"]: row["items"][0]["name"] for row in result["data"]["sources"]}


def audit(*, refresh=False):
    result = sdk.library.audit(SERIES_NAME, as_of="2026-08-01", refresh=refresh)
    assert result["status"] in {"updates_available", "up_to_date", "not_configured"}, result
    return (result["status"], result["data"]["local_episode_count"], result["data"].get("expected_aired"),
            tuple(item["episode"] for item in result["data"].get("missing_sample", [])))


@pytest.mark.parametrize("key", CHANGES)
def test_effective_source_changes_partition_cache_and_unchanged_reads_stay_hot(offline, key):
    web, replay = offline
    initial = search(), audit()
    assert initial == ({"jellyfin": f"{OLD_LIBRARY}/account-one"}, ("updates_available", 1, 2, (2,)))
    baseline = len(replay.reads)
    assert (search(), audit()) == initial and len(replay.reads) == baseline
    save(web, {key: CHANGES[key]})
    current = search(), audit()
    cold_reads = replay.reads[baseline:]
    if key == "JELLYFIN_ENABLED":
        assert not cold_reads and not current[0] and current[1][0] == "not_configured"
    else:
        active_servers = 2 if key == "EMBY_ENABLED" else 1
        assert sum(action == "search" for action, *_ in cold_reads) == (0 if key in METADATA_KEYS else active_servers)
        assert sum(action == "inventory" for action, *_ in cold_reads) == active_servers
        assert sum(action == "tmdb_detail" for action, *_ in cold_reads) == 1
        assert sum(action == "tmdb_season" for action, *_ in cold_reads) == 1
        assert current[1][2] == (3 if key == "TMDB_API_URL" else 2)
        if key == "TMDB_API_KEY":
            assert ("tmdb_detail", OLD_TMDB, CHANGES[key]) in cold_reads
        if key == "PROXY_URL":
            assert ("proxy", OLD_TMDB, "") in cold_reads
        if key == "JELLYFIN_USER_ID":
            assert ("inventory", OLD_LIBRARY, CHANGES[key]) in cold_reads
    after = len(replay.reads)
    assert (search(), audit()) == current and len(replay.reads) == after


def test_search_late_old_backend_response_cannot_replace_new_scope_cache(offline):
    web, replay = offline
    started, release = replay.gate("search", OLD_LIBRARY)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            old = pool.submit(search)
            assert started.wait(3)
            save(web, {"JELLYFIN_URL": f"http://{NEW_LIBRARY}"})
            expected = {"jellyfin": f"{NEW_LIBRARY}/account-one"}
            assert search() == expected
            release.set()
            assert old.result(4) == {"jellyfin": f"{OLD_LIBRARY}/account-one"}
            assert search() == expected
            assert replay.hosts("search") == [OLD_LIBRARY, NEW_LIBRARY]
        finally:
            release.set()


@pytest.mark.parametrize("old_first", [False, True])
def test_audit_configuration_scopes_have_independent_flights_and_publishers(offline, old_first):
    web, replay = offline
    old_inventory = replay.gate("inventory", OLD_LIBRARY)
    new_inventory = replay.gate("inventory", NEW_LIBRARY)
    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            old = pool.submit(audit)
            assert old_inventory[0].wait(3)
            save(web, {"JELLYFIN_URL": f"http://{NEW_LIBRARY}"})
            fresh = pool.submit(audit)
            assert new_inventory[0].wait(3)
            reader_started = threading.Event()

            def reread():
                reader_started.set()
                return audit()

            reader = pool.submit(reread)
            assert reader_started.wait(3)
            if old_first:
                old_inventory[1].set()
                assert old.result(4) == ("updates_available", 1, 2, (2,))
                assert not fresh.done() and not reader.done()
            new_inventory[1].set()
            assert fresh.result(4) == reader.result(4) == ("up_to_date", 2, 2, ())
            old_inventory[1].set()
            assert old.result(4) == ("updates_available", 1, 2, (2,))
            assert audit() == ("up_to_date", 2, 2, ())
            assert replay.hosts("inventory") == [OLD_LIBRARY, NEW_LIBRARY]
        finally:
            old_inventory[1].set()
            new_inventory[1].set()


def test_bound_runtime_snapshot_selects_its_own_effective_cache_scope(offline):
    web, replay = offline
    snapshot = config.capture_runtime_config_snapshot()
    save(web, {"JELLYFIN_URL": f"http://{NEW_LIBRARY}", "TMDB_API_URL": f"http://{NEW_TMDB}/3"})
    current = search(), audit()
    with config.use_runtime_config_snapshot(snapshot):
        prior = search(), audit()
        assert prior == ({"jellyfin": f"{OLD_LIBRARY}/account-one"}, ("updates_available", 1, 2, (2,)))
        assert (search(), audit()) == prior
    assert current == ({"jellyfin": f"{NEW_LIBRARY}/account-one"}, ("updates_available", 2, 3, (3,)))
    assert (search(), audit()) == current
    assert replay.hosts("search") == replay.hosts("inventory") == [NEW_LIBRARY, OLD_LIBRARY]
    assert replay.hosts("tmdb_detail") == [NEW_TMDB, OLD_TMDB]


@pytest.mark.parametrize("bound_snapshot", [False, True])
def test_local_and_tmdb_change_between_audit_reads(offline, bound_snapshot):
    web, replay = offline
    before = config.capture_runtime_config_snapshot()
    gate = replay.gate("inventory", OLD_LIBRARY)

    def old_read():
        with config.use_runtime_config_snapshot(before) if bound_snapshot else nullcontext():
            return audit()

    updated = {"JELLYFIN_URL": f"http://{NEW_LIBRARY}", "TMDB_API_URL": f"http://{NEW_TMDB}/3"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            prior = pool.submit(old_read)
            assert gate[0].wait(3)
            save(web, updated)
            current = audit()
            assert current == ("updates_available", 2, 3, (3,))
            gate[1].set()
            old_result = prior.result(4)
            assert audit() == current
            save(web, {key: OLD_CONFIG[key] for key in updated})
            rolled_back = audit()
            expected = ("updates_available", 1, 2, (2,))
            assert rolled_back == old_result == expected
            assert replay.hosts("inventory") == [OLD_LIBRARY, NEW_LIBRARY]
            assert replay.hosts("tmdb_detail") == [NEW_TMDB, OLD_TMDB]
            metadata_hosts = replay.hosts("tmdb_detail")
            refreshed = audit(refresh=True)
            assert refreshed == ("updates_available", 1, 2, (2,))
            assert replay.hosts("inventory") == [OLD_LIBRARY, NEW_LIBRARY, OLD_LIBRARY]
            assert replay.hosts("tmdb_detail") == [*metadata_hosts, OLD_TMDB]
        finally:
            gate[1].set()


def test_real_config_save_and_runtime_rebuild_refresh_search_and_episode_inventory(offline):
    web, replay = offline
    old_runtime = get_agent_kernel_runtime()
    before = sdk.library.search("Known movie", media_type="movie", limit=8)
    old_audit = sdk.library.audit(SERIES_NAME, as_of="2026-08-01")
    assert sdk.library.search("Known movie", media_type="movie", limit=8) == before
    assert sdk.library.audit(SERIES_NAME, as_of="2026-08-01") == old_audit
    save(web, {"JELLYFIN_URL": f"http://{NEW_LIBRARY}"})
    assert get_agent_kernel_runtime() is not old_runtime
    after = sdk.library.search("Known movie", media_type="movie", limit=8)
    new_audit = sdk.library.audit(SERIES_NAME, as_of="2026-08-01")
    assert sdk.library.search("Known movie", media_type="movie", limit=8) == after
    assert sdk.library.audit(SERIES_NAME, as_of="2026-08-01") == new_audit
    assert before["data"]["sources"][0]["items"][0]["name"] == f"{OLD_LIBRARY}/account-one"
    item = after["data"]["sources"][0]["items"][0]
    assert (item["name"], item["id"]) == (f"{NEW_LIBRARY}/account-one", f"movie-{NEW_LIBRARY}")
    assert (old_audit["status"], old_audit["data"]["local_episode_count"]) == ("updates_available", 1)
    assert (new_audit["status"], new_audit["data"]["local_episode_count"]) == ("up_to_date", 2)
    assert replay.hosts("search") == replay.hosts("inventory") == [OLD_LIBRARY, NEW_LIBRARY]
    assert OLD_CONFIG["JELLYFIN_API_KEY"] not in repr((before, after, old_audit, new_audit))
    assert OLD_CONFIG["TMDB_API_KEY"] not in repr((before, after, old_audit, new_audit))
