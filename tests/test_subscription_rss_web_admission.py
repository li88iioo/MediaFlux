"""订阅与 RSS 的真实 Web、SQLite 和下载交接回归。"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from unittest.mock import patch

import pytest
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

from fastapi.testclient import TestClient

from tests.support import FakeJsonResponse, initialized_web_runtime
from app import config, database as db
from app.clients.base import SeriesCandidate, SeriesEpisodeInventory, SeriesSearchResult
from app.clients.qbittorrent import TorrentTask
from app.clients.tmdb import TMDBClient
from app.indexers.models import IndexerPage, ResolvedDownload
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService
from app.main import create_app
from app.modules import download_dispatcher, media_subscriptions
from app.modules.download_tracker import DownloadTracker
from app.repositories import download_requests, media_subscriptions as subscription_repo, rss as rss_repo
from tests.test_indexer_service import FakeAdapter, item
from tests.test_media_episode_audit import _FakeMediaClient


def csrf(page):
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"|<meta\s+name="csrf-token"\s+content="([^"]+)"', page)
    assert match is not None
    return match[1] or match[2]


def magnet(number):
    return f"magnet:?xt=urn:btih:{number:040x}"


class Source(FakeAdapter):
    def __init__(self, releases):
        super().__init__("nyaa")
        self.releases = releases
        self.queries = []

    async def search(self, request):
        self.queries.append(request.query)
        return IndexerPage(list(self.releases(request.query)), request.page, False, True)

    async def resolve(self, stored_result):
        self.resolve_calls.append(stored_result.title)
        return ResolvedDownload("magnet", stored_result.magnet)


def release(title, number):
    return item("nyaa", title, magnet=magnet(number), seeders=255)


class Fixture:
    def __init__(self, stack):
        self.stack = stack
        self.web = stack.enter_context(ExitStack())
        self.details = {}
        self.inventory = {}
        self.calls = []
        self.metadata_calls = []
        self.library_calls = []
        self.feed = []
        self.qb_outcome = None
        self.gy_outcome = None
        stack.enter_context(initialized_web_runtime())
        config.set_and_save({"QB_URL": "http://qb.invalid"})
        stack.enter_context(patch("app.routes.subscriptions_api._wake_scheduler"))
        stack.enter_context(patch("app.modules.rss_subscriptions.wake_rss_scheduler"))
        stack.enter_context(patch("app.modules.media_subscription_notifications.drain_media_subscription_notifications"))
        stack.enter_context(patch("app.modules.download_tracker.get_download_tracker"))
        stack.enter_context(patch.object(media_subscriptions, "TMDBClient", side_effect=self.tmdb))
        stack.enter_context(patch("app.clients.tmdb.TMDBClient", side_effect=self.tmdb))
        stack.enter_context(patch("app.services._configured_media_sources", side_effect=self.media_sources))
        stack.enter_context(patch("app.modules.rss._fetch_rss_payload", side_effect=self.xml))
        stack.enter_context(patch.object(download_dispatcher, "_submit_qb", side_effect=self.submit))
        stack.enter_context(patch.object(download_dispatcher, "_submit_guangya", side_effect=self.submit_guangya))
        self.open_web()

    def open_web(self):
        self.web.close()
        self.client = self.web.enter_context(TestClient(create_app(start_background=False)))
        login = self.client.post("/login", data={
            "username": "admin", "password": "123456", "csrf_token": csrf(self.client.get("/login").text),
        }, follow_redirects=False)
        assert login.status_code == 302
        self.headers = {"X-CSRF-Token": csrf(self.client.get("/rss").text)}

    def register(self, tmdb_id, title, *, original="", aliases=(), year=2024, season=1, season_year=None, episodes=(1, 2), local=()):
        self.details[str(tmdb_id)] = {
            "id": tmdb_id, "name": title, "original_name": original or title, "original_language": "en",
            "first_air_date": f"{year}-01-01", "seasons": [{"season_number": season,
                  "episode_count": len(episodes), "air_date": f"{season_year or year}-01-01"}],
            "alternative_titles": {"results": [{"title": alias} for alias in aliases]},
            "fixture_episodes": episodes,
        }
        self.inventory[str(tmdb_id)] = list(local)

    def get(self, url, **kwargs):
        parsed = urlsplit(url)
        match = re.search(r"/tv/(\d+)(?:/season/(\d+))?$", parsed.path)
        assert match, parsed.path
        identity, season = match.groups()
        params = kwargs.get("params") or parse_qs(parsed.query)
        self.metadata_calls.append((identity, season, bool(params.get("append_to_response"))))
        detail = self.details[identity]
        if season:
            return FakeJsonResponse({"season_number": int(season), "episodes": [
                {"episode_number": ep, "season_number": int(season), "air_date": "2025-01-01"} for ep in detail["fixture_episodes"]
            ]})
        result = {key: value for key, value in detail.items() if key != "fixture_episodes"}
        if not params.get("append_to_response"):
            result.pop("alternative_titles", None)
        return FakeJsonResponse(result)

    def close(self):
        return None

    def tmdb(self):
        return TMDBClient(api_key="fixture", retries=0, proxy_url="", session=self)

    def media_sources(self):
        fixture = self

        class Library(_FakeMediaClient):
            def find_series_candidates_by_tmdb(self, tmdb_id, limit=20, *, parent_id="", identity_batch=None):
                identity = str(tmdb_id)
                fixture.library_calls.append(identity)
                return SeriesSearchResult(candidates=[SeriesCandidate(
                    identity, fixture.details[identity]["name"], "2024", identity
                )], total=1)

            def list_series_episode_inventory(self, series_id, **_kwargs):
                positions = fixture.inventory[str(series_id)]
                return SeriesEpisodeInventory(episodes=positions, total=len(positions))

        return [("jellyfin", "fixture", "http://library.invalid", Library(SeriesSearchResult()))]

    def xml(self, *_args, **_kwargs):
        items = "".join(f"<item><title>{escape(title)}</title><guid>{guid}</guid><link>{magnet(number)}</link></item>"
                        for title, guid, number in self.feed)
        return (f'<rss version="2.0"><channel><title>audit</title>{items}</channel></rss>'.encode(), {})

    def submit(self, row, **_kwargs):
        self.calls.append({"id": row["id"], "source": row["source_value"], "origin": row["origin"], "target": "qb"})
        if self.qb_outcome is not None:
            return dict(self.qb_outcome)
        return {"ok": True, "task_id": row["source_value"].rsplit(":", 1)[-1]}

    def submit_guangya(self, row, **_kwargs):
        self.calls.append({"id": row["id"], "source": row["source_value"], "origin": row["origin"], "target": "guangya"})
        if self.gy_outcome is not None:
            return dict(self.gy_outcome)
        task_id = f"cloud-{row['id']}"
        return {"ok": True, "task_id": task_id, "task_ids": [task_id], "batch_count": 1}

    def request(self, method, path, *, status=200, **kwargs):
        response = self.client.request(method, path, headers=self.headers, **kwargs)
        assert response.status_code == status, (method, path, response.status_code, response.text)
        return response.json()

    def subscribe(self, tmdb_id, *, target="qb"):
        return self.request("POST", "/api/subscriptions/media", status=201, json={
            "tmdb_id": str(tmdb_id), "media_type": "tv", "action": "auto",
            "download_target": target, "sites": ["nyaa"], "monitor_mode": "missing",
        })["subscription"]["id"]

    def check(self, sid):
        return self.request("POST", f"/api/subscriptions/media/{sid}/check")["result"]

    def add_rss(self, name, tmdb_id=None, *, target="qb"):
        spec = {"name": name, "urls": "https://feed.invalid/releases", "parser": "mikan",
                "action": "download", "download_method": target}
        if tmdb_id:
            spec.update(media_tmdb_id=str(tmdb_id), skip_existing_episodes=True)
        return self.request("POST", "/api/rss/subscriptions", json=spec)["id"]

    def rss(self, sid, action):
        return self.request("POST", f"/api/rss/subscriptions/{sid}/{action}")

    def use_source(self, source):
        service = IndexerService(registry=IndexerRegistry({"nyaa": source}), result_store=IndexerResultStore())
        # 真实 Web 的候选、两级通知与下载必须看到同一结果库；重开 Web 后释放旧库。
        self.web.enter_context(patch("app.indexers.runtime._service", service))
        self.stack.callback(lambda: asyncio.run(service.aclose()))
        return service

    @staticmethod
    def rss_rows(sid):
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT e.id,e.guid,e.status,e.download_request_id,m.media_key,m.skip_reason "
                "FROM rss_entries e LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id WHERE e.rss_item_id=? ORDER BY e.id",
                (sid,),
            )
            return [dict(row) for row in rows]


@pytest.fixture
def runtime():
    with ExitStack() as stack:
        yield Fixture(stack)


def test_incomplete_season_blocks_auto_search_until_complete(runtime):
    runtime.register(202, "Star Echo", episodes=(2,), local=[(1, 1)])
    runtime.details["202"]["seasons"][0]["episode_count"] = 2
    source = Source(lambda _: [release("Star Echo (2024) S01E02 1080p WEB-DL", 2020)])
    service = runtime.use_source(source)
    sid = runtime.subscribe(202)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        result = runtime.check(sid)
        assert result["status"] == "inconclusive" and result["unverified_seasons"] == [1]
        assert not source.queries and not runtime.calls
        runtime.details["202"]["fixture_episodes"] = (1, 2)
        result = runtime.check(sid)
    assert result["auto_submitted"] == 1
    assert [row["source"] for row in runtime.calls] == [magnet(2020)]


def test_rejected_first_query_keeps_looking_for_a_submittable_result(runtime):
    runtime.register(201, "Star Echo", local=[(1, 1)])
    spinoff = release("Star Echo: Aftermath (2024) S01E02 2160p WEB-DL", 2010)
    proper = release("Star Echo (2024) S01E02 1080p WEB-DL", 2011)
    source = Source(lambda query: [spinoff] if query == "Star Echo S01E02" else [proper])
    service = runtime.use_source(source)
    sid = runtime.subscribe(201)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        result = runtime.check(sid)
    assert source.queries == ["Star Echo S01E02", "Star Echo"]
    assert result["auto_submitted"] == 1 and source.resolve_calls == [proper.title]
    assert [row["source"] for row in runtime.calls] == [proper.magnet]
    candidates = subscription_repo.list_media_subscription_candidates(sid, statuses=())
    assert {row["title"]: row["status"] for row in candidates} == {proper.title: "submitted", spinoff.title: "available"}


@pytest.mark.parametrize("title,aliases,season,episode,year,published_year,name,spinoff", [
    ("Evil or Live", (), 1, 1, 2017, 2017,
     "[Erai-raws] Evil or Live - 01 [1080p][Multiple Subtitle].mkv",
     "[Erai-raws] Evil or Live Aftermath - 01 [1080p][Multiple Subtitle].mkv"),
    ("約會大作戰", ("DATE A LIVE",), 5, 12, 2013, 2024,
     "[ANi] 約會大作戰 DATE A LIVE S05E12 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4",
     "[ANi] 約會大作戰 DATE A LIVE Aftermath S05E12 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"),
    ("一斩苍穹", ("GuAn",), 1, 20, 2026, 2026,
     "[GM-Team][国漫][一斩苍穹][GuAn][2026][20[GB][4K HEVC 10Bit].mp4",
     "[GM-Team][国漫][一斩苍穹][GuAn Aftermath][2026][20[GB][4K HEVC 10Bit].mp4"),
], ids=["erai-bare-episode", "ani-bilingual", "gm-bracket-repair"])
def test_common_release_formats_submit_only_the_verified_work(runtime, title, aliases, season, episode, year,
                                                              published_year, name, spinoff):
    runtime.register(251, title, aliases=aliases, year=year, season=season, season_year=published_year, episodes=(episode,))
    source = Source(lambda _: [release(spinoff, 2511), release(name, 2512)])
    service = runtime.use_source(source)
    sid = runtime.subscribe(251)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        result = runtime.check(sid)
    assert result["auto_submitted"] == 1 and source.resolve_calls == [name]
    assert [row["source"] for row in runtime.calls] == [magnet(2512)]


@pytest.mark.parametrize("rediscovered", [False, True], ids=["rolled-window", "rediscovered"])
def test_first_rss_binding_rechecks_pending_against_the_current_library(runtime, rediscovered):
    runtime.register(322, "Bound Show", local=[(1, 1), (1, 2)])
    sid = runtime.add_rss("Previously unbound")
    old = ("Bound Show S01E01 1080p WEB-DL", "old", 3221)
    runtime.feed = [old]
    runtime.rss(sid, "refresh")
    before, = runtime.rss_rows(sid)
    assert before["status"] == "pending" and before["media_key"] is None
    runtime.request("PUT", f"/api/rss/subscriptions/{sid}", json={
        "media_tmdb_id": "322", "skip_existing_episodes": True,
    })
    runtime.feed = [old] if rediscovered else [("Bound Show S01E02 1080p WEB-DL", "latest", 3222)]
    result = runtime.rss(sid, "auto")["result"]
    after = runtime.rss_rows(sid)
    assert not runtime.calls
    assert result["refresh"]["library_skipped"] == 1 and result["downloaded"] == 0
    assert after[0]["id"] == before["id"] and after[0]["download_request_id"] is None
    assert (after[0]["status"], after[0]["media_key"], result["deferred"]) == (
        ("skipped", "tmdb:322:tv:S01E001", 0) if rediscovered else ("pending", None, 1)
    )


@pytest.mark.parametrize("first", ["subscription", "rss"])
@pytest.mark.parametrize("same_hash", [False, True], ids=["two-magnets", "same-magnet"])
def test_automatic_entries_share_same_episode_target_after_database_recovery(runtime, first, same_hash):
    runtime.register(421, "Lavender Console", episodes=(2,))
    rss_id = runtime.add_rss("Shared feed", 421)
    runtime.feed = [("Lavender Console S01E02 2160p WEB-DL", "recent", 421 if same_hash else 422)]
    source = Source(lambda _: [release("Lavender Console (2024) S01E02 1080p WEB-DL", 421)])
    sid = runtime.subscribe(421)
    service = runtime.use_source(source)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        if first == "subscription":
            assert runtime.check(sid)["auto_submitted"] == 1
            db.init_db()
            result = runtime.rss(rss_id, "auto")["result"]
            assert result["downloaded"] == 0
            if same_hash:
                row, = runtime.rss_rows(rss_id)
                assert row["download_request_id"] == runtime.calls[0]["id"]
        else:
            assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 1
            db.init_db()
            checked = runtime.check(sid)
            assert (checked["missing_count"], checked["inflight_count"], checked["auto_submitted"]) == (0, 1, 0)
    assert len(runtime.calls) == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0] == 1
    request = download_requests.get_download_request(runtime.calls[0]["id"])
    assert request is not None and request["qb_status"] == "submitted"


@pytest.mark.parametrize("target", ["guangya", "qb", "both"])
def test_postprocess_review_is_not_an_active_download_or_a_satisfied_subscription(runtime, target):
    runtime.register(522, "Harbor Review", episodes=(2,))
    sid = runtime.subscribe(522, target=target)
    source = Source(lambda _: [release("Harbor Review (2024) S01E02 1080p WEB-DL", 522)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["auto_submitted"] == 1
        request_id = runtime.calls[0]["id"]
        fields = {}
        if target != "qb":
            fields.update(gy_status="completed", organize_started=-1, organize_status="stopped", strm_status="skipped")
        if target != "guangya":
            fields.update(qb_status="completed", local_import_status="failed" if target == "both" else "requires_manual")
        download_requests.update_download_request_and_sync_media_admission(request_id, status="completed", **fields)
        db.init_db()
        runtime.open_web()
        repeated = runtime.check(sid)
        assert repeated["status"] == "inconclusive" and repeated["inflight_count"] == 0
        assert repeated["review_request_ids"] == [request_id] and "后处理" in repeated["summary"]
        assert repeated["auto_submitted"] == 0 and repeated["missing_count"] == 0
        if target != "qb":
            fields.update(organize_started=1, organize_status="completed")
        if target != "guangya":
            fields.update(local_import_status="completed")
        download_requests.update_download_request_and_sync_media_admission(request_id, **fields)
        runtime.inventory["522"] = [(1, 2)]
        completed = runtime.check(sid)
        assert completed["status"] == "satisfied" and not completed.get("review_request_ids")
        assert len(runtime.calls) == (2 if target == "both" else 1)


def test_unknown_receipt_remains_visible_on_recheck_with_original_request(runtime):
    runtime.register(523, "Frost Lantern", episodes=(2,))
    source = Source(lambda _: [release("Frost Lantern (2024) S01E02 1080p WEB-DL", 523)])
    service = runtime.use_source(source)
    sid = runtime.subscribe(523)
    runtime.qb_outcome = {"ok": False, "failure_code": "qb_outcome_unknown", "outcome_unknown": True,
                          "error": "fixture connection lost after submission"}
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        assert runtime.check(sid)["auto_review"] == 1
        db.init_db()
        runtime.open_web()
        repeated = runtime.check(sid)
    admission, = subscription_repo.list_active_media_download_admissions(sid)
    request_id = admission["request_id"]
    assert request_id == runtime.calls[0]["id"] and len(runtime.calls) == 1
    request = download_requests.get_download_request(request_id)
    assert request is not None and request["qb_status"] == "outcome_unknown"
    assert repeated["status"] == "inconclusive" and repeated["inflight_count"] == 1
    assert repeated["review_request_ids"] == [request_id]
    workflow = runtime.request("GET", f"/api/subscriptions/media/{sid}")["workflow"]
    assert workflow["primary"] == "manual_review" and workflow["manual_review_count"] == 1
    assert workflow["downloading_count"] == 0 and workflow["attention_reasons"]


@pytest.mark.parametrize("backend,field", [("qb", "qb_status"), ("guangya", "gy_status")])
def test_unfinished_rss_submission_is_reviewable_immediately_after_restart(runtime, backend, field):
    runtime.register(524, "Quay Light", episodes=(2,))
    rss_id = runtime.add_rss("Unknown delivery", 524, target=backend)
    runtime.feed = [("Quay Light S01E02 2160p WEB-DL", "crash", 5241)]
    runtime.rss(rss_id, "refresh")
    entry, = runtime.rss_rows(rss_id)
    entry_id = entry["id"]
    # 重建后端已开始、RSS 尚未来得及收尾的持久化检查点。
    request_key = f"btih:{5241:040x}"
    assert rss_repo.claim_rss_entry(entry_id)
    rss_repo.bind_rss_entry_download(entry_id, request_key, backend, automatic=True)
    request_id, created = download_requests.create_download_request(
        request_key, "magnet", source_value=magnet(5241), origin=f"rss:{rss_id}", initial_targets=backend,
    )
    assert created
    request = download_requests.get_download_request(request_id)
    assert request is not None and request[field] == "submitting"
    entry, = runtime.rss_rows(rss_id)
    assert entry["status"] == "submitting" and entry["download_request_id"] == request_id

    db.init_db()
    runtime.open_web()
    request = download_requests.get_download_request(request_id)
    assert request is not None and request[field] == "manual_review"
    review, = runtime.request("GET", f"/api/rss/entries?subscription_id={rss_id}&status=failed")["items"]
    assert review["status"] == "failed" and not review["processed"]
    assert review["delivery"]["request_id"] == request_id
    assert review["delivery"]["backend_status"] == "manual_review"
    assert review["delivery"]["review_required"] and not review["delivery"]["retryable"]
    repeated = runtime.request("POST", f"/api/rss/entries/{entry_id}/download", status=400)
    assert repeated["review_required"] and repeated["request_id"] == request_id
    assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 0
    assert runtime.calls == []
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0] == 1


@pytest.mark.parametrize("first", ["subscription", "rss"])
def test_concurrent_same_target_holds_through_resolution_and_backend_submission(runtime, first):
    runtime.register(601, "Harbor Light", episodes=(2,))
    rss_id = runtime.add_rss("Shared concurrent feed", 601)
    runtime.feed = [("Harbor Light S01E02 2160p WEB-DL", "recent", 6011)]
    sid = runtime.subscribe(601)
    source = Source(lambda _: [release("Harbor Light (2024) S01E02 1080p WEB-DL", 6012)])
    service = runtime.use_source(source)
    start_release, continue_release = threading.Event(), threading.Event()
    start_backend, continue_backend = threading.Event(), threading.Event()
    resolve, bind = source.resolve, rss_repo.bind_rss_entry_download

    async def hold_resolver(stored):
        start_release.set()
        assert await asyncio.to_thread(continue_release.wait, 10)
        return await resolve(stored)

    def hold_binding(entry_id, key, backend, *, automatic=False):
        bind(entry_id, key, backend, automatic=automatic)
        start_release.set()
        assert continue_release.wait(10)

    def hold_backend(row, **options):
        start_backend.set()
        assert continue_backend.wait(10)
        return runtime.submit(row, **options)

    def check_queued_peer():
        if first == "subscription":
            result = runtime.rss(rss_id, "auto")["result"]
            assert (result["downloaded"], result["pending"]) == (0, 1)
            pending, = runtime.rss_rows(rss_id)
            assert pending["status"] == "pending" and pending["download_request_id"] is None
        else:
            result = runtime.check(sid)
            assert (result["missing_count"], result["inflight_count"], result["auto_submitted"]) == (0, 1, 0)

    with ExitStack() as stack:
        stack.enter_context(patch.object(media_subscriptions, "get_indexer_service", return_value=service))
        stack.enter_context(patch.object(download_dispatcher, "_submit_qb", side_effect=hold_backend))
        if first == "subscription":
            stack.enter_context(patch.object(source, "resolve", new=hold_resolver))
        else:
            stack.enter_context(patch.object(rss_repo, "bind_rss_entry_download", side_effect=hold_binding))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        future = (executor.submit(runtime.check, sid) if first == "subscription"
                  else executor.submit(runtime.rss, rss_id, "auto"))
        try:
            assert start_release.wait(5)
            with db.get_conn() as conn:
                assert conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0] == 0
            check_queued_peer()
            continue_release.set()
            assert start_backend.wait(5)
            # 模拟后端仍阻塞时，独立连接取得写锁并提交，排除持有 SQLite 写事务跨网络。
            with db.get_conn() as conn:
                conn.execute("PRAGMA busy_timeout=200")
                conn.execute("BEGIN IMMEDIATE")
                assert conn.execute("UPDATE rss_items SET name=name WHERE id=?", (rss_id,)).rowcount == 1
            check_queued_peer()
        finally:
            continue_release.set()
            continue_backend.set()
        result = future.result(10)
    assert (result["auto_submitted"] if first == "subscription" else result["result"]["downloaded"]) == 1
    assert len(runtime.calls) == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0] == 1
    if first == "rss":
        assert source.queries == []


def test_shared_admission_allows_a_different_target(runtime):
    runtime.register(610, "River Signal", episodes=(2,))
    cloud_id = runtime.add_rss("Cloud feed", 610, target="guangya")
    runtime.feed = [("River Signal S01E02 2160p WEB-DL", "cloud", 6101)]
    source = Source(lambda _: [release("River Signal (2024) S01E02 1080p WEB-DL", 6102)])
    service = runtime.use_source(source)
    sid = runtime.subscribe(610)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        assert runtime.check(sid)["auto_submitted"] == 1
    original_id = runtime.calls[0]["id"]
    assert runtime.rss(cloud_id, "auto")["result"]["downloaded"] == 1
    cloud_entry, = runtime.rss_rows(cloud_id)
    request = download_requests.get_download_request(cloud_entry["download_request_id"])
    assert request is not None and request["gy_status"] == "submitted" and request["id"] != original_id
    assert len(runtime.calls) == 2


def test_cancelled_same_target_releases_the_other_automatic_entry(runtime):
    runtime.register(610, "River Signal", episodes=(2,))
    source = Source(lambda _: [release("River Signal (2024) S01E02 1080p WEB-DL", 6102)])
    service = runtime.use_source(source)
    sid = runtime.subscribe(610)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=service):
        assert runtime.check(sid)["auto_submitted"] == 1
    original_id = runtime.calls[0]["id"]
    rss_id = runtime.add_rss("Same target feed", 610)
    runtime.feed = [("River Signal S01E02 720p WEB-DL", "qb", 6103)]
    assert runtime.rss(rss_id, "auto")["result"]["pending"] == 1
    download_requests.update_download_request_and_sync_media_admission(original_id, status="cancelled", qb_status="cancelled")
    assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 1
    history = download_requests.get_download_request(original_id)
    assert history is not None and history["qb_status"] == "cancelled"
    assert len(runtime.calls) == 2


@pytest.mark.parametrize("position,match,auto", [
    ("S01E02", "exact_episode", 1),
    ("S01E02-S01E04", "episode_pack", 0),
    ("S01E02-S02E02", "unknown", 0),
    ("S01E02-S02E01", "unknown", 0),
    ("S01E02+S02E02", "unknown", 0),
])
def test_cross_season_titles_never_count_as_verified_single_episodes(runtime, position, match, auto):
    runtime.register(620, "Granite Orbit", episodes=(2,))
    sid = runtime.subscribe(620)
    title = f"Granite Orbit (2024) {position} 1080p WEB-DL.mkv"
    source = Source(lambda _: [release(title, 6201)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        result = runtime.check(sid)
    assert result["auto_submitted"] == len(source.resolve_calls) == len(runtime.calls) == auto
    candidate, = runtime.request("GET", f"/api/subscriptions/media/{sid}/candidates")
    assert f"季集匹配：{match}" in candidate["match_reasons"]


@pytest.mark.parametrize("rss_target,same_hash,receipt_lost", [
    ("qb", False, False), ("guangya", False, False), ("qb", True, False),
    ("qb", True, True), ("guangya", True, True),
])
def test_dual_target_auto_dispatches_only_the_uncovered_backend(runtime, rss_target, same_hash, receipt_lost):
    runtime.register(621, "Marble Signal", episodes=(2,))
    rss = runtime.add_rss("Single target source", 621, target=rss_target)
    runtime.feed = [("Marble Signal S01E02 2160p WEB-DL", "rss", 6211)]
    fault = (patch.object(download_dispatcher, "_finalize_submission_state", side_effect=sqlite3.OperationalError)
             if receipt_lost else nullcontext())
    with fault:
        rss_result = runtime.rss(rss, "auto")["result"]
    assert rss_result["downloaded"] == int(not receipt_lost)
    assert rss_result["review_required"] is receipt_lost
    original_id = runtime.calls[0]["id"]
    original = download_requests.get_download_request(original_id)
    assert original is not None
    original_field = "qb_status" if rss_target == "qb" else "gy_status"
    assert original[original_field] == ("manual_review" if receipt_lost else "submitted")
    sid = runtime.subscribe(621, target="both")
    source = Source(lambda _: [release("Marble Signal (2024) S01E02 1080p WEB-DL", 6211 if same_hash else 6212)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        first = runtime.check(sid)
        assert len(runtime.calls) == 2 and len(source.resolve_calls) == 1
        assert first["auto_submitted"] == 1 and not first.get("auto_existing")
        db.init_db()
        runtime.open_web()
        repeated = runtime.check(sid)
    peer_id = runtime.calls[1]["id"]
    assert len(runtime.calls) == 2 and (original_id == peer_id) == same_hash
    peer = download_requests.get_download_request(peer_id)
    assert peer is not None
    missing = "guangya" if rss_target == "qb" else "qb"
    assert peer["targets"] == ("both" if same_hash else missing)
    assert peer["gy_status" if missing == "guangya" else "qb_status"] == "submitted"
    if receipt_lost:
        assert peer[original_field] == "manual_review" and peer["error"] == original["error"]
        assert repeated["review_request_ids"] == [original_id]
    else:
        assert repeated["status"] == "satisfied" and repeated["missing_count"] == 0


def test_rss_supplement_receipt_is_local_to_the_selected_backend(runtime):
    qb = runtime.add_rss("qB feed", target="qb")
    cloud = runtime.add_rss("Cloud feed", target="guangya")
    runtime.feed = [("Marble Signal S01E02 1080p WEB-DL", "resource", 6215)]
    with patch.object(download_dispatcher, "_finalize_submission_state", side_effect=sqlite3.OperationalError):
        assert runtime.rss(qb, "auto")["result"]["review_required"]
    request_id = runtime.calls[0]["id"]
    assert runtime.rss(cloud, "auto")["result"]["downloaded"] == 1
    assert [(call["target"], call["id"]) for call in runtime.calls] == [("qb", request_id), ("guangya", request_id)]

    db.init_db()
    runtime.open_web()
    (original,) = runtime.request("GET", "/api/rss/entries", params={"subscription_id": qb})["items"]
    (supplement,) = runtime.request("GET", "/api/rss/entries", params={"subscription_id": cloud})["items"]
    assert original["delivery"]["request_id"] == supplement["delivery"]["request_id"] == request_id
    assert original["delivery"]["backend_status"] == "manual_review" and original["delivery"]["review_required"]
    assert supplement["delivery"]["backend_status"] == "submitted" and not supplement["delivery"]["review_required"]
    repeated = runtime.request("POST", f"/api/rss/entries/{supplement['id']}/download")["result"]
    assert repeated["existing"] and len(runtime.calls) == 2


def test_same_hash_dual_target_peer_claims_the_unstarted_backend_after_rss_wins(runtime):
    from app.indexers import downloads as indexer_downloads

    runtime.register(625, "Canal Relay", episodes=(2,))
    rss = runtime.add_rss("Same-content qB feed", 625)
    runtime.feed = [("Canal Relay S01E02 2160p WEB-DL", "rss", 6251)]
    sid = runtime.subscribe(625, target="both")
    source = Source(lambda _: [release("Canal Relay (2024) S01E02 1080p WEB-DL", 6251)])
    service = runtime.use_source(source)
    rss_bound, allow_rss = threading.Event(), threading.Event()
    cloud_pending, allow_cloud = threading.Event(), threading.Event()
    real_bind, real_dispatch = rss_repo.bind_rss_entry_download, indexer_downloads.dispatch_request

    def bind(*args, **kwargs):
        real_bind(*args, **kwargs)
        rss_bound.set()
        assert allow_rss.wait(10)

    def dispatch(request_id, target, **kwargs):
        if target == "guangya":
            cloud_pending.set()
            assert allow_cloud.wait(10)
        return real_dispatch(request_id, target, **kwargs)

    with (patch.object(media_subscriptions, "get_indexer_service", return_value=service),
          patch.object(rss_repo, "bind_rss_entry_download", side_effect=bind),
          patch.object(indexer_downloads, "dispatch_request", side_effect=dispatch),
          ThreadPoolExecutor(max_workers=2) as pool):
        first = pool.submit(runtime.rss, rss, "auto")
        try:
            assert rss_bound.wait(5)
            second = pool.submit(runtime.check, sid)
            assert cloud_pending.wait(5)
            allow_rss.set()
            assert first.result(10)["result"]["downloaded"] == 1
            assert len(runtime.calls) == 1
        finally:
            allow_rss.set()
            allow_cloud.set()
        second.result(10)
    assert len(runtime.calls) == 2 and runtime.calls[0]["id"] == runtime.calls[1]["id"]
    row = download_requests.get_download_request(runtime.calls[0]["id"])
    assert row is not None and (row["targets"], row["qb_status"], row["gy_status"]) == ("both", "submitted", "submitted")


@pytest.mark.parametrize("guid", ["same", "different"])
def test_replacing_rss_feed_only_submits_new_source_after_restart(runtime, guid):
    from app.modules.rss_scheduler import RSSScheduler

    sid = runtime.add_rss("Original")
    endpoint = f"/api/rss/subscriptions/{sid}"
    runtime.request("PUT", endpoint, json={"action": "subscribe"})
    runtime.feed = [("Old Series S01E07", "same", 3101)]
    runtime.rss(sid, "refresh")
    runtime.request("PUT", endpoint, json={
        "action": "download", "urls": "https://new-feed.invalid/feed",
        "download_method": "guangya", "refresh_interval_minutes": 10,
    })
    runtime.feed = [("New Series S01E01", guid, 4101)]
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("UPDATE rss_items SET last_refreshed_at=NULL WHERE id=?", (sid,))
    RSSScheduler()._execute(sid, "download")
    old, new = runtime.rss_rows(sid)
    assert old["status"] == "skipped" and old["skip_reason"] and not old["download_request_id"]
    assert new["status"] == "downloaded"
    assert [(item["source"], item["target"]) for item in runtime.calls] == [(magnet(4101), "guangya")]


@pytest.mark.parametrize("backend", ["qb", "guangya"])
def test_manual_skip_survives_rss_retention_and_is_reversible(runtime, backend):
    from app.modules.rss_scheduler import RSSScheduler

    sid = runtime.add_rss("Keep skip", target=backend)
    runtime.feed = [("Autumn S01E07", "unchanged", 3101)]
    runtime.rss(sid, "refresh")

    def mark(processed):
        row, = runtime.rss_rows(sid)
        result = runtime.request("POST", "/api/rss/entries/mark", json={"entry_ids": [row["id"]], "processed": processed})
        assert result["updated"] == 1

    mark(True)
    with db.get_conn() as conn:
        conn.execute("UPDATE rss_entries SET processed_at=datetime('now','localtime','-8 days') WHERE rss_item_id=?", (sid,))
    assert RSSScheduler()._run_cleanup_if_due() == 1
    assert runtime.rss_rows(sid) == []
    db.init_db()
    for _ in range(2):
        assert runtime.rss(sid, "auto")["result"]["downloaded"] == 0
    assert not runtime.calls
    assert runtime.rss_rows(sid)[0]["status"] == "skipped"
    mark(False)
    assert runtime.rss(sid, "auto")["result"]["downloaded"] == 1
    assert [(item["source"], item["target"]) for item in runtime.calls] == [(magnet(3101), backend)]


@pytest.mark.parametrize("backend,states", [
    ("qb", {"status": "downloading", "qb_status": "downloading"}),
    ("qb", {"status": "completed", "qb_status": "completed", "local_import_status": "pending"}),
    ("guangya", {"status": "completed", "gy_status": "completed", "organize_status": "queued"}),
], ids=["qb-transfer", "qb-import", "guangya-organize"])
def test_rss_retention_preserves_old_owned_download_and_postprocessing(runtime, backend, states):
    from app.modules.rss_scheduler import RSSScheduler

    runtime.register(622, "Walnut Screen", episodes=(2,))
    rss = runtime.add_rss("Retained receipt", 622, target=backend)
    runtime.feed = [("Walnut Screen S01E02 2160p WEB-DL", "original", 6221)]
    assert runtime.rss(rss, "auto")["result"]["downloaded"] == 1
    original_id = runtime.calls[0]["id"]
    download_requests.update_download_request_and_sync_media_admission(original_id, **states)
    with db.get_conn() as conn:
        conn.execute("UPDATE rss_entries SET processed_at=datetime('now','localtime','-8 days') WHERE rss_item_id=?", (rss,))
    assert RSSScheduler()._run_cleanup_if_due() == 0
    db.init_db()
    runtime.open_web()
    sid = runtime.subscribe(622, target=backend)
    source = Source(lambda _: [release("Walnut Screen (2024) S01E02 1080p WEB-DL", 6222)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["inflight_count"] == 1
    original, = runtime.rss_rows(rss)
    assert original["download_request_id"] == original_id and not source.queries
    assert len(runtime.calls) == 1


@pytest.mark.parametrize("held_count", [100, 301], ids=["round-quota", "read-page"])
def test_rss_batch_quota_can_reach_older_episode_past_all_held_entries(runtime, held_count):
    runtime.register(623, "Silver Spindle", episodes=(2,))
    sid = runtime.subscribe(623)
    source = Source(lambda _: [release("Silver Spindle (2024) S01E02 1080p WEB-DL", 6231)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["auto_submitted"] == 1
    rss = runtime.add_rss("RSS queue", 623)
    free = ("Silver Spindle S01E03 1080p WEB-DL", "free", 6232)
    runtime.feed = [free]
    runtime.rss(rss, "refresh")
    runtime.feed.extend(("Silver Spindle S01E02 1080p WEB-DL", f"held-{n}", 6240 + n) for n in range(held_count))
    # 已由订阅持有的另一份资源必须直接等待，不能先写 submitting 再撤回。
    with db.get_conn() as conn:
        conn.execute(
            "CREATE TRIGGER reject_held_claim BEFORE UPDATE OF status ON rss_entries "
            "WHEN OLD.guid LIKE 'held-%' AND NEW.status='submitting' "
            "BEGIN SELECT RAISE(ABORT,'unexpected temporary claim'); END"
        )
    first = runtime.rss(rss, "auto")["result"]
    repeated = runtime.rss(rss, "auto")["result"]
    oldest, *held = runtime.rss_rows(rss)
    assert first["downloaded"] == 1 and repeated["downloaded"] == 0
    assert first["pending"] == repeated["pending"] == len(held) == held_count
    assert oldest["guid"] == "free" and oldest["status"] == "downloaded"
    assert all(entry["status"] == "pending" and not entry["download_request_id"] for entry in held)
    assert [call["source"] for call in runtime.calls] == [magnet(6231), magnet(6232)]


def remove_admission_target_scope_to_test_upgrade():
    with db.get_conn() as conn:
        for suffix in ("qb", "guangya", "scope"):
            conn.execute(f"DROP INDEX idx_media_download_admissions_active_{suffix}")
        conn.execute("ALTER TABLE media_download_admissions DROP COLUMN retry_parent_id")
        conn.execute("ALTER TABLE media_download_admissions DROP COLUMN target_scope")
        conn.execute(
            "CREATE UNIQUE INDEX idx_media_download_admissions_active ON media_download_admissions(media_key) "
            "WHERE status IN ('claimed','dispatching','submitted','downloading','processing')"
        )
        conn.execute("PRAGMA user_version=50")


@pytest.mark.parametrize("legacy", [False, True], ids=["new-handoff", "upgrade-v50"])
def test_completed_dual_target_failure_recheck_points_to_original_and_only_retries_failed_backend(runtime, legacy):
    runtime.register(624, "Harbor Dial", episodes=(2,))
    sid = runtime.subscribe(624, target="both")
    source = Source(lambda _: [release("Harbor Dial (2024) S01E02 1080p WEB-DL", 6241)])
    runtime.qb_outcome = {"ok": False, "failure_code": "qb_auth_failed", "error": "fixture rejected credentials"}
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["auto_submitted"] == 1
        assert len(runtime.calls) == 2
        original_id = runtime.calls[0]["id"]
        download_requests.update_download_request_and_sync_media_admission(
            original_id, status="completed", gy_status="completed", organize_status="completed", organize_started=1,
        )
        db.init_db()
        runtime.open_web()
        repeated = runtime.check(sid)
    assert repeated["status"] == "inconclusive" and repeated["inflight_count"] == 0
    assert repeated["review_request_ids"] == [original_id] and len(runtime.calls) == 2
    assert "失败" in repeated["summary"]
    runtime.qb_outcome = None
    emulate_legacy = (
        patch.object(subscription_repo, "_transfer_media_download_admissions_conn", return_value=0)
        if legacy else nullcontext()
    )
    with emulate_legacy:
        fixed = runtime.request("POST", f"/api/downloads/issues/{original_id}/resubmit", json={"target": "qb"})
    assert fixed["source_request_id"] == original_id and fixed["succeeded"] == ["qb"]
    original = download_requests.get_download_request(original_id)
    assert original is not None and original["gy_status"] == "completed"
    assert len(runtime.calls) == 3

    successor_id = fixed["request_id"]
    assert successor_id != original_id
    qb_task = TorrentTask(
        hash=magnet(6241).rsplit(":", 1)[-1], name="Harbor Dial", progress=0.25, state="error",
        save_path="/fixture", content_path="/fixture/harbor.mkv", size=100, downloaded=25,
        dlspeed=0, upspeed=0, eta=0, ratio=0, category="", added_on=0,
    )
    with patch.object(DownloadTracker, "_qb_tasks", return_value=(True, [qb_task])):
        assert DownloadTracker().run_once() >= 1
    failed = download_requests.get_download_request(successor_id)
    assert failed is not None and failed["status"] == "failed" and failed["qb_status"] == "failed"
    if legacy:
        remove_admission_target_scope_to_test_upgrade()
    db.init_db()
    runtime.open_web()
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        repeated = runtime.check(sid)
    assert repeated["status"] == "inconclusive" and repeated["review_request_ids"] == [successor_id]
    workflow = runtime.request("GET", f"/api/subscriptions/media/{sid}")["workflow"]
    assert workflow["primary"] == "manual_review" and workflow["review_request_ids"] == [successor_id]
    candidate, = runtime.request("GET", f"/api/subscriptions/media/{sid}/candidates")
    assert candidate["delivery"]["request_id"] == successor_id
    assert candidate["delivery"]["qb_status"] == "failed" and candidate["delivery"]["gy_status"] == "completed"
    receipts = candidate["delivery"]["target_requests"]
    assert receipts["qb"]["request_id"] == successor_id and receipts["guangya"]["request_id"] == original_id
    assert len(runtime.calls) == 3
    assert runtime.request("GET", "/api/downloads/issues")["items"][0]["id"] == successor_id

    retried = runtime.request("POST", f"/api/downloads/issues/{successor_id}/resubmit", json={"target": "qb"})
    assert retried["succeeded"] == ["qb"]
    assert [call["target"] for call in runtime.calls].count("guangya") == 1
    assert len(runtime.calls) == 4


@pytest.mark.parametrize("legacy", [False, True], ids=["live-transfer", "upgrade-v50"])
def test_season_pack_shared_request_preserves_all_episode_owners(runtime, legacy):
    runtime.register(625, "Harbor Light", episodes=(1, 2))
    sid = runtime.subscribe(625, target="both")
    runtime.request("PUT", f"/api/subscriptions/media/{sid}", json={"action": "confirm"})
    pack = release("Harbor Light (2024) S01E01-S01E02 1080p WEB-DL", 6251)
    source = Source(lambda _: [pack])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["candidate_count"] == 2
        candidates, download_path = f"/api/subscriptions/media/{sid}/candidates", f"/api/subscriptions/media/{sid}/download"
        first, second = runtime.request("GET", candidates)
        assert (first["episode"], second["episode"]) == (1, 2)
        accepted = runtime.request("POST", download_path, json={"candidate_id": first["id"]})
        reused = runtime.request("POST", download_path, status=409, json={"candidate_id": second["id"]})
    origin = accepted["request_id"]
    assert reused["request_id"] == origin and [call["target"] for call in runtime.calls] == ["qb", "guangya"]
    download_requests.update_download_request_and_sync_media_admission(
        origin, status="completed", qb_status="completed", gy_status="failed", local_import_status="completed",
    )
    emulate_legacy = (
        patch.object(subscription_repo, "_transfer_media_download_admissions_conn", return_value=0)
        if legacy else nullcontext()
    )
    with emulate_legacy, patch.object(download_dispatcher, "_recover_guangya_magnet_torrent", return_value=None):
        resubmitted = runtime.request("POST", f"/api/downloads/issues/{origin}/resubmit", json={"target": "guangya"})
    successor = resubmitted["request_id"]
    assert resubmitted["succeeded"] == ["guangya"] and successor != origin
    if legacy:
        remove_admission_target_scope_to_test_upgrade()
    for _ in range(2):
        db.init_db()
    runtime.open_web()
    assert download_requests.update_download_request_and_sync_media_admission(
        successor, status="manual_review", gy_status="outcome_unknown", error="guangya: fixture receipt unknown",
    ) == 2
    views = runtime.request("GET", candidates)
    assert {candidate["episode"] for candidate in views} == {1, 2}
    for candidate in views:
        delivery = candidate["delivery"]
        assert delivery["request_id"] == successor and delivery["gy_status"] == "outcome_unknown"
        assert delivery["target_requests"]["qb"]["request_id"] == origin
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["review_request_ids"] == [successor]
    rss_id = runtime.add_rss("Cloud feed", 625, target="guangya")
    runtime.feed = [(f"Harbor Light S01E{episode:02d} 1080p WEB-DL", f"alternate-{episode}", 6251 + episode)
                    for episode in (1, 2)]
    result = runtime.rss(rss_id, "auto")["result"]
    assert result["downloaded"] == 0 and result["pending"] == 2
    assert all(item["status"] == "pending" and item["download_request_id"] is None for item in runtime.rss_rows(rss_id))
    assert [call["target"] for call in runtime.calls] == ["qb", "guangya", "guangya"]


@pytest.mark.parametrize("first_target", ["qb", "guangya"])
@pytest.mark.parametrize("same_hash", [False, True], ids=["new-resource", "same-resource"])
def test_active_subscription_can_add_the_other_target_after_revision_change(runtime, first_target, same_hash):
    runtime.register(631, "Marble Signal", episodes=(2,))
    original = release("Marble Signal (2024) S01E02 2160p WEB-DL", 6311)
    sid = runtime.subscribe(631, target=first_target)
    source = Source(lambda _: [original])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["auto_submitted"] == 1
    original_id = runtime.calls[0]["id"]
    result = runtime.request("PUT", f"/api/subscriptions/media/{sid}", json={"download_target": "both"})
    assert result["download_target"] == "both"
    db.init_db()
    runtime.open_web()
    peer = "guangya" if first_target == "qb" else "qb"
    new = original if same_hash else release("Marble Signal (2024) S01E02 1080p WEB-DL", 6312)
    source = Source(lambda _: [new])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["candidate_count"] == 1
        assert [(call["target"], call["source"]) for call in runtime.calls] == [
            (first_target, original.magnet), (peer, new.magnet),
        ]
        queried = list(source.queries)
        repeated = runtime.check(sid)
    assert repeated["status"] == "satisfied" and repeated["inflight_count"] == 1
    assert source.queries == queried and len(runtime.calls) == 2
    assert (runtime.calls[1]["id"] == original_id) == same_hash
    if first_target == "qb" and not same_hash:
        download_requests.update_download_request_and_sync_media_admission(
            original_id, status="completed", qb_status="completed", local_import_status="completed",
        )
        runtime.inventory["631"] = [(1, 2)]
        with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
            assert runtime.check(sid)["local_count"] == 1
        runtime.inventory["631"] = []
        rss_id = runtime.add_rss("Concurrent cloud feed", 631, target=peer)
        runtime.feed = [("Marble Signal S01E02 2160p WEB-DL", "peer", 6313)]
        assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 0
        assert len(runtime.calls) == 2


@pytest.mark.parametrize(("target", "pending", "finished"), [
    ("qb", {"qb_status": "completed", "local_import_status": "pending"},
     {"local_import_status": "completed"}),
    ("guangya", {"gy_status": "completed", "organize_status": "queued"},
     {"organize_status": "completed", "organize_started": 1}),
])
def test_delete_rss_waits_for_selected_download_postprocessing(runtime, target, pending, finished):
    runtime.register(632, "Walnut Screen", episodes=(2,))
    rss_id = runtime.add_rss("Existing receipt", 632, target=target)
    runtime.feed = [("Walnut Screen S01E02 2160p WEB-DL", "old", 6321)]
    assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 1
    before, = runtime.rss_rows(rss_id)
    rid = before["download_request_id"]
    download_requests.update_download_request_and_sync_media_admission(rid, status="completed", **pending)
    runtime.request("DELETE", f"/api/rss/subscriptions/{rss_id}", status=409)
    db.init_db()
    runtime.open_web()
    assert runtime.rss_rows(rss_id) == [before]
    sid = runtime.subscribe(632, target=target)
    source = Source(lambda _: [release("Walnut Screen (2024) S01E02 1080p WEB-DL", 6322)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["inflight_count"] == 1 and not source.queries
    assert len(runtime.calls) == 1

    download_requests.update_download_request_and_sync_media_admission(rid, **finished)
    runtime.inventory["632"] = [(1, 2)]
    assert runtime.request("DELETE", f"/api/rss/subscriptions/{rss_id}")["success"]
    assert not runtime.rss_rows(rss_id)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)):
        assert runtime.check(sid)["local_count"] == 1
    assert len(runtime.calls) == 1


@pytest.mark.parametrize("target", ["qb", "guangya"])
def test_single_target_subscription_ignores_other_target_unknown_on_shared_rss_request(runtime, target):
    runtime.register(633, "Quartz Relay", episodes=(2,))
    rss_id = runtime.add_rss("One backend", 633, target=target)
    runtime.feed = [("Quartz Relay S01E02 2160p WEB-DL", "rss", 6331)]
    assert runtime.rss(rss_id, "auto")["result"]["downloaded"] == 1
    request_id = runtime.calls[0]["id"]
    peer = "guangya" if target == "qb" else "qb"
    unknown = {"ok": False, "failure_code": f"{peer}_outcome_unknown", "error": "fixture lost receipt"}
    if peer == "qb":
        runtime.qb_outcome = unknown
    else:
        runtime.gy_outcome = {**unknown, "outcome_unknown": True}
    config.set_and_save({"INDEXER_SEARCH_ENABLED": "true"})
    indexer = Source(lambda _: [release("Quartz Relay (2024) S01E02 2160p WEB-DL", 6331)])
    with patch("app.routes.indexers_api.get_indexer_service", return_value=runtime.use_source(indexer)):
        found, = runtime.request("GET", "/api/indexers/search", params={"q": "Quartz Relay", "sites": "nyaa"})["items"]
        added = runtime.request("POST", "/api/indexers/download", status=502,
                                json={"target": peer, "result_id": found["result_id"]})
    assert added["request_id"] == request_id and len(runtime.calls) == 2
    issue, = runtime.request("GET", "/api/downloads/issues")["items"]
    assert [stage["key"] for stage in issue["stages"]] == [peer]
    sid = runtime.subscribe(633, target=target)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(indexer)):
        before = runtime.check(sid)
        assert runtime.request("POST", f"/api/downloads/issues/{request_id}/clear")["ok"]
        db.init_db()
        runtime.open_web()
        after = runtime.check(sid)
    assert before["status"] == after["status"] == "satisfied"
    assert not before.get("review_request_ids") and not after.get("review_request_ids")
    selected = download_requests.get_download_request(request_id)
    assert selected is not None and selected["gy_status" if peer == "guangya" else "qb_status"] == "outcome_unknown"
    assert len(runtime.calls) == 2


def test_cold_indexer_result_invalidates_subscription_candidate_before_next_use(runtime):
    from app.modules import media_subscription_notifications as notices
    from app.repositories import media_experience

    runtime.register(634, "Slate Window", episodes=(2,))
    sid = runtime.subscribe(634)
    runtime.request("PUT", f"/api/subscriptions/media/{sid}", json={"action": "confirm"})
    rule = media_experience.get_notification_rule(sid)
    assert rule is not None
    assert media_experience.set_notification_rule(
        sid, expected_rule_revision=rule["revision"], expected_subscription_revision=rule["subscription_revision"],
        updates={"enabled": True, "notify_on_missing": True},
    )
    source = Source(lambda _: [release("Slate Window (2024) S01E02 1080p WEB-DL", 6341)])
    with patch.object(media_subscriptions, "get_indexer_service", return_value=runtime.use_source(source)), \
            patch.object(notices, "drain_media_subscription_notifications"):
        assert runtime.check(sid)["candidate_count"] == 1
    candidates_path = f"/api/subscriptions/media/{sid}/candidates"
    download_path = f"/api/subscriptions/media/{sid}/download"
    old, = runtime.request("GET", candidates_path)
    assert media_experience.list_notification_outbox()[0]["status"] == "pending"
    db.init_db()
    runtime.open_web()
    assert media_experience.claim_due_notifications() == []
    assert media_experience.list_notification_outbox()[0]["status"] == "discarded"
    assert runtime.request("GET", candidates_path) == []
    cold = runtime.use_source(source)
    with patch.object(media_subscriptions, "get_indexer_service", return_value=cold), \
            patch.object(notices, "drain_media_subscription_notifications"):
        response = runtime.request("POST", download_path, status=410, json={"candidate_id": old["id"]})
        assert response["code"] == "candidate_expired"
        assert runtime.request("GET", candidates_path) == [] and not source.resolve_calls and not runtime.calls
        assert runtime.check(sid)["candidate_count"] == 1
        assert len(media_experience.claim_due_notifications()) == 1
        fresh, = runtime.request("GET", candidates_path)
        assert fresh["id"] != old["id"] and fresh["title"] == old["title"]
        accepted = runtime.request("POST", download_path, json={"candidate_id": fresh["id"]})
    assert accepted["ok"] and len(runtime.calls) == 1
