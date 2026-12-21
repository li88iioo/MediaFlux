"""SUB-02：真实订阅服务 / 选源 / 下载准入链路的离线换源回归。"""
from __future__ import annotations

from tests.support import seed_media_subscription_candidates

import asyncio
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.clients.http import HttpInvalidResponse
from app.indexers import downloads
from app.indexers.models import IndexerItem, IndexerPage, ResolvedDownload
from app.indexers.providers.base import IndexerAdapter
from app.indexers.registry import IndexerRegistry
from app.indexers.result_store import IndexerResultStore
from app.indexers.service import IndexerService
from app.modules import download_dispatcher, media_subscription_scheduler, media_subscriptions
from app.modules import telegram_notification_center as notification_center
from app.modules import telegram_notification_policy as notification_policy
from app.modules.media_subscription_notifications import drain_media_subscription_notifications
from app.modules.media_subscriptions import (
    MediaSubscriptionError,
    MediaSubscriptionService,
)
from app.notifier import TelegramSendResult, render_event
from app.repositories.media_experience import get_notification_rule, set_notification_rule
from tests.support import IsolatedDatabaseTestCase


class OfflineSource:
    """只替换资源站的外部检索 / resolver，保留真实聚合、结果存储和排序。"""

    site_id = "nyaa"
    site_name = "Offline source"
    default_enabled = True

    def __init__(self, items):
        self.items = items
        self.fail_titles = set()
        self.search_positions = []
        self.resolve_titles = []
        self.before_resolve = None
        self.resolved_by_title = {}

    async def search(self, request):
        self.search_positions.append((request.season, request.episode))
        return IndexerPage(items=list(self.items), page=request.page, has_more=False, pagination_supported=True)

    async def resolve(self, item):
        self.resolve_titles.append(item.title)
        if self.before_resolve is not None:
            self.before_resolve(item)
        if item.title in self.fail_titles:
            raise HttpInvalidResponse("invalid private upstream response")
        return self.resolved_by_title.get(item.title, ResolvedDownload("magnet", item.magnet))

    def http_client_for_result(self, _item):
        return SimpleNamespace(max_response_bytes=2 * 1024 * 1024)


class MediaSubscriptionCandidateFailoverTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            for table in (
                "media_download_admissions", "media_subscription_candidates",
                "media_subscription_runs", "media_subscriptions", "download_requests",
            ):
                conn.execute(f"DELETE FROM {table}")

    def scenario(self, media_type="movie", *, episode_count=1, failures=(0,), clock=None):
        title = "Candidate Movie" if media_type == "movie" else "Candidate Series"
        subscription_id = media_subscriptions_repo.add_media_subscription(
            provider="tmdb", external_id="86034", tmdb_id="86034",
            media_type=media_type, title=title, original_title=title,
            year="2020", action="auto", download_target="qb", sites=["nyaa"],
        )
        items = []
        published = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for episode in range(1, episode_count + 1):
            position = "2020" if media_type == "movie" else f"S01E{episode:02d}"
            for codec in ("H264", "x264"):
                index = len(items)
                items.append(IndexerItem(
                    site_id="nyaa", site_name="Offline source",
                    title=f"{title} {position} 1080p WEB-DL {codec}",
                    detail_url=f"https://fixture.invalid/{index}",
                    download_state="ready", download_kinds=("magnet", "torrent"),
                    magnet=f"magnet:?xt=urn:btih:{index + 1:040x}",
                    seeders=100 - index,
                    published_at=published - timedelta(seconds=index),
                ))
        source = OfflineSource(items)
        source.fail_titles = {items[index].title for index in failures}
        indexer = IndexerService(
            registry=IndexerRegistry(cast(dict[str, IndexerAdapter], {"nyaa": source})),
            result_store=IndexerResultStore(),
            clock=clock,
        )
        self.addCleanup(lambda: asyncio.run(indexer.aclose()))
        self.enterContext(patch.object(media_subscriptions, "get_indexer_service", return_value=indexer))
        original_bool = media_subscriptions.config.get_bool
        self.enterContext(patch.object(
            media_subscriptions.config, "get_bool",
            side_effect=lambda key, default=False: True if key == "INDEXER_SEARCH_ENABLED" else original_bool(key, default),
        ))
        self.enterContext(patch.object(media_subscriptions, "_tmdb_detail", return_value={
            "title": title, "name": title, "original_title": title, "original_name": title,
            "release_date": "2020-01-01", "seasons": [{"season_number": 1}],
        }))
        self.enterContext(patch.object(media_subscriptions, "TMDBClient", return_value=SimpleNamespace(
            tv_season_detail=lambda *_: {"episodes": [
                {"episode_number": episode, "air_date": "2020-01-01"}
                for episode in range(1, episode_count + 1)
            ]}, close=lambda: None,
        )))
        self.enterContext(patch.object(media_subscriptions, "inspect_media_identity_sources", return_value=[{
            "server_type": "jellyfin", "status": "ready", "present": False,
        }]))
        self.enterContext(patch.object(media_subscriptions, "inspect_series_episode_sources", return_value=[{
            "server_type": "jellyfin", "status": "ready", "episodes": [],
        }]))
        backend = self.enterContext(patch.object(
            download_dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "offline-qb"},
        ))
        self.enterContext(patch.object(
            download_dispatcher, "_submit_guangya", side_effect=AssertionError("unexpected guangya backend"),
        ))
        return subscription_id, source, indexer, backend

    def episode_numbering_scenario(self, missing_episode, *, clock=None):
        subscription_id, source, indexer, backend = self.scenario("tv", failures=(), clock=clock)
        title = "Candidate Series"
        service = MediaSubscriptionService()
        service.update_subscription(subscription_id, {"monitor_mode": "selected", "seasons": [2]})
        first_season: dict[str, int | None] = {"season_number": 1, "episode_count": None}
        detail = {"id": 86034, "name": title, "original_name": title, "seasons": [
            {"season_number": 0, "episode_count": 5}, first_season,
            {"season_number": 2, "episode_count": 15, "air_date": "2020-04-01"},
        ]}
        self.enterContext(patch.object(media_subscriptions, "_tmdb_detail", return_value=detail))

        def season_detail(tmdb_id, season):
            self.assertEqual((tmdb_id, season), ("86034", 2))
            return {"season_number": 2, "episodes": [
                {"episode_number": number, "air_date": "2020-04-01"} for number in range(1, 16)
            ]}

        self.enterContext(patch.object(media_subscriptions, "TMDBClient", return_value=SimpleNamespace(
            tv_season_detail=season_detail, close=lambda: None,
        )))
        self.enterContext(patch.object(media_subscriptions, "inspect_series_episode_sources", return_value=[{
            "server_type": "jellyfin", "status": "ready", "selected": {"tmdb_id": "86034"},
            "episodes": [(2, number) for number in range(1, 16) if number != missing_episode],
        }]))
        from app.indexers import runtime

        self.enterContext(patch.object(runtime, "_service", indexer))
        self.enterContext(media_subscriptions_repo.bind_candidate_results(runtime.indexer_result_available))
        self.enterContext(patch.object(media_subscription_scheduler, "get_media_subscription_service", return_value=service))
        source.items = [replace(source.items[0], title=f"{title} 2020 S02E03 第15集 1080p WEB-DL H264")]
        return subscription_id, service, source, backend, first_season

    def run_numbering_poll(self, scheduler, subscription_id, *, status="missing"):
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET next_check_at='2000-01-01 00:00:00' WHERE id=?", (subscription_id,))
        self.assertEqual(scheduler.run_due(), 1)
        with scheduler._lock:
            worker = scheduler._workers.get(subscription_id)
        if worker is not None:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
        run = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]
        self.assertEqual((run["trigger_type"], run["status"]), ("scheduler", status), dict(run))

    def test_due_poll_keeps_cumulative_number_as_review_candidate_and_finds_correct_release_next(self):
        current = datetime.now(timezone.utc)
        sid, service, source, backend, _ = self.episode_numbering_scenario(15, clock=lambda: current)
        scheduler = media_subscription_scheduler.MediaSubscriptionScheduler()
        self.addCleanup(scheduler.stop, 2)

        self.run_numbering_poll(scheduler, sid)
        self.assert_check_persisted(sid, candidates=1, submitted=0, missing=1)
        backend.assert_not_called()
        self.assertEqual((self.admissions(sid), self.request_count(), source.resolve_titles), ([], 0, []))
        candidate, = service.list_candidates(sid)
        self.assertEqual((candidate["title"], candidate["status"], candidate["request_id"]), (source.items[0].title, "available", None))
        self.assertIn("发布名的季集编号不一致，需核对实际文件", candidate["match_reasons"])

        current += timedelta(minutes=5)
        correct = replace(source.items[0], title="Candidate Series 2020 S02E15 第15集 1080p WEB-DL H264",
                          magnet=f"magnet:?xt=urn:btih:{20:040x}")
        source.items = [correct]
        self.run_numbering_poll(scheduler, sid)
        self.assert_check_persisted(sid, candidates=1, submitted=1, missing=1)
        self.assertEqual(set(source.search_positions), {(2, 15)})
        self.assertEqual(source.resolve_titles, [correct.title])
        backend.assert_called_once()
        admission, = self.admissions(sid)
        request = download_requests_repo.get_download_request(admission["request_id"])
        assert request is not None
        self.assertEqual((admission["season"], admission["episode"], request["qb_status"]), (2, 15, "submitted"))
        searches = len(source.search_positions)
        self.run_numbering_poll(scheduler, sid, status="satisfied")
        result = service.get_subscription(sid)["result"]
        self.assertEqual((result["missing_count"], result["inflight_count"], len(source.search_positions)), (0, 1, searches))
        backend.assert_called_once()

    def test_due_poll_requires_complete_tmdb_offset_before_submitting_the_season_episode(self):
        sid, _, source, backend, first_season = self.episode_numbering_scenario(3)
        scheduler = media_subscription_scheduler.MediaSubscriptionScheduler()
        self.addCleanup(scheduler.stop, 2)

        self.run_numbering_poll(scheduler, sid)
        self.assert_check_persisted(sid, candidates=1, submitted=0, missing=1)
        backend.assert_not_called()
        self.assertEqual((self.admissions(sid), self.request_count(), source.resolve_titles), ([], 0, []))
        searches = len(source.search_positions)

        first_season["episode_count"] = 12
        self.run_numbering_poll(scheduler, sid)
        self.assert_check_persisted(sid, candidates=1, submitted=1, missing=1)
        self.assertGreater(len(source.search_positions), searches)
        self.assertEqual(set(source.search_positions), {(2, 3)})
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_called_once()
        admission, = self.admissions(sid)
        self.assertEqual((admission["season"], admission["episode"], admission["status"]), (2, 3, "submitted"))

    def capture_notifications(self, subscription_id, *, level="standard"):
        rule = get_notification_rule(subscription_id)
        assert rule is not None
        assert set_notification_rule(
            subscription_id, expected_rule_revision=rule["revision"],
            expected_subscription_revision=rule["subscription_revision"], updates={"enabled": True},
        )
        self.enterContext(patch.object(notification_policy, "notifications_enabled", return_value=True))
        self.enterContext(patch.object(notification_policy, "notification_level", return_value=level))
        self.enterContext(patch.multiple(
            notification_center,
            _dispatch_stop=threading.Event(),
            notification_target_chat_id=lambda chat=None: chat or "100",
        ))
        self.enterContext(patch.object(notification_center, "wake_telegram_notification_dispatcher"))
        return self.enterContext(patch.object(
            notification_center, "send_event_result", return_value=TelegramSendResult(True, message_id=100),
        ))

    @staticmethod
    def admissions(subscription_id):
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM media_download_admissions WHERE subscription_id=? ORDER BY id",
                (subscription_id,),
            )]

    @staticmethod
    def request_count():
        with db.get_conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0]

    def assert_check_persisted(self, subscription_id, *, candidates, submitted, missing):
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert row is not None
        payload = json.loads(row["result_json"])
        run = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]
        self.assertEqual((row["status"], run["status"]), ("missing", "missing"))
        self.assertEqual((payload["candidate_count"], payload["auto_submitted"]), (candidates, submitted))
        self.assertEqual(int(row["missing_count"]), missing)
        self.assertEqual(len(json.loads(row["missing_json"])), missing)
        self.assertEqual(row["last_error"], "")
        return payload

    def _pending_search(self):
        from app.indexers import runtime
        from app.modules import media_subscription_notifications as notices

        sid, source, indexer, backend = self.scenario("tv", failures=())
        self.enterContext(patch.object(runtime, "_service", indexer))
        self.enterContext(media_subscriptions_repo.bind_candidate_results(runtime.indexer_result_available))
        service = MediaSubscriptionService()
        service.update_subscription(sid, {"action": "confirm"})
        self.capture_notifications(sid)
        with patch.object(notices, "drain_media_subscription_notifications"):
            asyncio.run(service.check_subscription(sid))
        self.assertEqual(len(service.list_candidates(sid)), 2)
        backend.assert_not_called()
        return sid, service, source, indexer.result_store

    def test_indexer_reload_retires_pending_candidates_and_first_queue_notice(self):
        from app.indexers import runtime
        from app.repositories import media_experience

        sid, service, _, _ = self._pending_search()
        old = service.list_candidates(sid)[0]
        with patch.object(runtime, "run_indexer_awaitable_sync", side_effect=lambda coro, **_: asyncio.run(coro)), patch(
            "app.modules.telegram_resource_search.shutdown_telegram_indexer_worker", return_value=True,
        ):
            self.assertTrue(runtime.refresh_indexer_configuration()["web"])
        self.assertEqual(media_experience.claim_due_notifications(), [])
        self.assertEqual(service.get_subscription(sid)["workflow"]["available_candidate_count"], 0)
        self.assertEqual(service.list_candidates(sid), [])
        self.assertEqual(media_subscriptions_repo.get_media_subscription_stats()["candidate_total"], 0)
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(service.download_candidate(old["id"], "qb"))
        self.assertEqual((raised.exception.status_code, raised.exception.code), (410, "candidate_expired"))

    def test_capacity_eviction_filters_agent_page_and_pending_telegram_notice(self):
        from app.modules import media_subscription_notifications as notices
        from app.repositories import telegram_notifications as telegram

        sid, service, source, store = self._pending_search()
        with patch.object(notification_center._dispatch_stop, "is_set", return_value=True):
            self.assertTrue(notices.drain_media_subscription_notifications())
        with db.get_conn() as conn:
            key = conn.execute("SELECT event_key FROM telegram_notification_outbox "
                               "WHERE topic='media_subscription' AND status='pending'").fetchone()[0]
        store.max_entries = 2
        store.put(source.items[0])
        page = service.list_candidate_page(sid, limit=1, offset=0)
        self.assertEqual(len(page["items"]), 1)
        self.assertFalse(page["has_more"])
        self.assertEqual(service.get_subscription(sid)["workflow"]["available_candidate_count"], 1)
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_subscription_candidates "
                                         "WHERE subscription_id=? AND status='available'", (sid,)).fetchone()[0], 2)
        self.assertEqual(len(service.list_candidates(sid)), 1)
        store.put(source.items[1])
        self.assertEqual(telegram.claim_due_notifications(event_key=key), [])
        self.assertEqual(service.list_candidates(sid), [])

    def test_check_counts_only_usable_candidates_when_next_episode_displaces_first(self):
        from app.indexers import runtime

        sid, source, indexer, backend = self.scenario("tv", episode_count=2, failures=())
        self.enterContext(patch.object(runtime, "_service", indexer))
        self.enterContext(media_subscriptions_repo.bind_candidate_results(runtime.indexer_result_available))
        indexer.result_store.max_entries = len(source.items)
        service = MediaSubscriptionService()
        service.update_subscription(sid, {"action": "confirm"})
        checked = asyncio.run(service.check_subscription(sid))
        current = service.list_candidates(sid)
        self.assertEqual([row["episode"] for row in current], [2, 2])
        self.assertEqual(checked["subscription"]["candidate_count"], len(current))
        self.assertEqual(checked["result"]["candidate_count"], len(current))
        self.assert_check_persisted(sid, candidates=2, submitted=0, missing=2)
        self.assertEqual(source.resolve_titles, [])
        backend.assert_not_called()

    def test_failed_indexer_shutdown_cannot_keep_unusable_candidates_actionable(self):
        from app.indexers import runtime
        from app.repositories import media_experience

        sid, service, _, _ = self._pending_search()
        indexer = runtime.get_indexer_service()
        with patch.object(indexer.registry, "aclose", side_effect=OSError("offline fixture")):
            with self.assertRaises(OSError):
                asyncio.run(runtime.shutdown_indexer_service())
        self.assertIs(runtime.get_indexer_service(), indexer)
        self.assertEqual(service.list_candidates(sid), [])
        self.assertEqual(media_experience.claim_due_notifications(), [])
        asyncio.run(runtime.shutdown_indexer_service())

    def test_movie_resolver_failure_tries_healthy_candidate_and_persists_run(self):
        subscription_id, source, _indexer, backend = self.scenario()
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles, [item.title for item in source.items])
        backend.assert_called_once()
        admissions = self.admissions(subscription_id)
        self.assertEqual(len(admissions), 2)
        self.assertEqual((admissions[0]["status"], admissions[0]["request_id"]), ("failed", None))
        self.assertTrue(admissions[0]["completed_at"])
        self.assertTrue(admissions[1]["request_id"])
        self.assertEqual(self.request_count(), 1)
        first = media_subscriptions_repo.get_media_subscription_candidate(admissions[0]["candidate_id"])
        second = media_subscriptions_repo.get_media_subscription_candidate(admissions[1]["candidate_id"])
        assert first is not None
        self.assertEqual((first["status"], first["request_id"]), ("available", None))
        assert second is not None
        self.assertEqual((second["status"], second["request_id"]), ("submitted", admissions[1]["request_id"]))
        self.assert_check_persisted(subscription_id, candidates=2, submitted=1, missing=1)

    def test_movie_all_candidates_fail_before_submission_finishes_missing_run(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=(0, 1))
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 0)
        self.assertEqual(len(source.resolve_titles), 2)
        backend.assert_not_called()
        self.assertEqual([(row["status"], row["request_id"]) for row in self.admissions(subscription_id)],
                         [("failed", None), ("failed", None)])
        self.assertEqual(media_subscriptions_repo.list_active_media_download_admissions(subscription_id), [])
        self.assertEqual(self.request_count(), 0)
        self.assert_check_persisted(subscription_id, candidates=2, submitted=0, missing=1)

    def test_tv_exhausted_episode_continues_next_missing_episode_and_rotation(self):
        subscription_id, source, _indexer, backend = self.scenario(
            "tv", episode_count=2, failures=(0, 1, 2),
        )
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles, [item.title for item in source.items])
        backend.assert_called_once()
        admissions = self.admissions(subscription_id)
        self.assertEqual([(row["episode"], row["status"], row["request_id"]) for row in admissions[:3]],
                         [(1, "failed", None), (1, "failed", None), (2, "failed", None)])
        self.assertEqual(admissions[3]["episode"], 2)
        self.assertTrue(admissions[3]["request_id"])
        payload = self.assert_check_persisted(subscription_id, candidates=4, submitted=1, missing=2)
        self.assertEqual(payload["_search_rotation"], {"revision": 1, "season": 1, "episode": 2})
        self.assertNotIn("_search_rotation", checked["result"])

    def test_tv_spinoff_stays_available_without_filling_the_missing_episode(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", failures=())
        source.items = [replace(source.items[0], title="Candidate Series: Aftermath (2020) S01E01 1080p WEB-DL")]
        service = MediaSubscriptionService()

        preview = asyncio.run(service.preview_subscription_updates(subscription_id))
        self.assertEqual(preview["delivery"]["state"], "review_required")
        self.assertEqual(preview["resource_search"]["candidate_count"], 1)
        for _ in range(2):
            result = asyncio.run(service.check_subscription(subscription_id))["result"]
            self.assertEqual((result["status"], result["missing_count"], result["inflight_count"]), ("missing", 1, 0))
            self.assertEqual((result["candidate_count"], result["auto_submitted"]), (1, 0))
        available = media_subscriptions_repo.list_media_subscription_candidates(subscription_id)
        self.assertEqual([(item["title"], item["request_id"]) for item in available], [(source.items[0].title, None)])
        self.assertEqual(self.admissions(subscription_id), [])
        self.assertEqual(self.request_count(), 0)
        self.assertEqual(source.resolve_titles, [])
        backend.assert_not_called()

    def assert_classified_auto_submit(self, *, title, year, season, episode, release, other, aliases=()):
        read_detail = media_subscriptions._tmdb_detail
        subscription_id, source, _, backend = self.scenario("tv", failures=())
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET title=?,original_title=?,year=? WHERE id=?",
                         (title, title, year, subscription_id))
        source.items = [replace(source.items[0], title=other), replace(source.items[1], title=release)]
        detail = {"name": title, "original_name": title, "first_air_date": f"{year}-08-02", "genre_ids": [16],
                  "alternative_titles": {"results": [{"title": name} for name in aliases]},
                  "seasons": [{"season_number": season, "air_date": "2026-08-21" if season == 4 else f"{year}-08-02"}]}
        client = SimpleNamespace(
            detail_with_alternative_titles=Mock(return_value=detail),
            tv_season_detail=lambda *_: {"episodes": [{"episode_number": episode, "air_date": "2026-09-01"}]},
            close=lambda: None,
        )
        service = MediaSubscriptionService()
        with (patch.object(media_subscriptions, "_tmdb_detail", new=read_detail),
              patch.object(media_subscriptions, "TMDBClient", return_value=client)):
            preview = asyncio.run(service.preview_subscription_updates(subscription_id))
            self.assertEqual(preview["delivery"]["state"], "auto_eligible")
            candidates = preview["resource_search"]["items"][0]["candidates"]
            self.assertEqual({item["title"]: item["auto_eligible"] for item in candidates}, {release: True, other: False})
            self.assertEqual(self.request_count(), 0)
            result = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual(client.detail_with_alternative_titles.call_count, 2)
        self.assertEqual((result["candidate_count"], result["auto_submitted"]), (2, 1))
        backend.assert_called_once()
        self.assertEqual(source.resolve_titles, [release])
        admission, = self.admissions(subscription_id)
        self.assertEqual((admission["season"], admission["episode"], admission["status"]), (season, episode, "submitted"))

    def test_attached_extra_pack_is_not_offered_for_regular_episode(self):
        subscription_id, source, _, backend = self.scenario("tv", failures=())
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET title='沧元图',original_title='沧元图',year='2023' WHERE id=?",
                         (subscription_id,))
        source.items = [replace(source.items[0], title=(
            "[Happy Resource Sharing] The Demon Hunter Extra Episodes - 沧元图番外篇 (2024) (2024) [01-04][END] (1080P)"
        ))]
        client = SimpleNamespace(tv_season_detail=lambda *_: {
            "episodes": [{"episode_number": 93, "air_date": "2025-01-01"}],
        }, close=lambda: None)
        service = MediaSubscriptionService()
        detail = {"name": "沧元图", "original_name": "The Demon Hunter", "seasons": [{"season_number": 1}]}
        with (patch.object(media_subscriptions, "_tmdb_detail", return_value=detail),
              patch.object(media_subscriptions, "TMDBClient", return_value=client)):
            preview = asyncio.run(service.preview_subscription_updates(subscription_id))
            result = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual(preview["resource_search"]["candidate_count"], 0)
        self.assertEqual((result["missing_count"], result["candidate_count"], result["auto_submitted"]), (1, 0, 0))
        self.assertEqual(media_subscriptions_repo.list_media_subscription_candidates(subscription_id), [])
        backend.assert_not_called()

    def test_gm_team_bilingual_release_uses_verified_alias_and_season_year(self):
        self.assert_classified_auto_submit(
            title="诛仙", year="2022", season=4, episode=12, aliases=("Jade Dynasty",),
            release="[GM-Team][国漫][诛仙 第4季][Jade Dynasty Ⅳ][2026][12][HEVC][GB][4K].mkv",
            other="[GM-Team][国漫][诛仙 第4季][Jade Dynasty: Aftermath Ⅳ][2026][12][HEVC][GB][4K].mkv",
        )

    def test_gm_team_single_title_bare_episode_uses_existing_first_season_rule(self):
        self.assert_classified_auto_submit(
            title="牧神记", year="2024", season=1, episode=112,
            release="[GM-Team][国漫][牧神记][2024][112][AVC][GB][1080P].mp4",
            other="[GM-Team][国漫][牧神记 续篇][2024][112][AVC][GB][1080P].mp4",
        )

    def assert_failure_stops_round(self, subscription_id, source, backend, *, submitted):
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(raised.exception.code, "download_failed")
        self.assertFalse(raised.exception.can_try_next_candidate)
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        self.assertEqual(backend.call_count, int(submitted))
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "failed")
        get_media_subscription_result = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result is not None
        self.assertEqual(get_media_subscription_result["status"], "error")
        return self.admissions(subscription_id)

    def test_invalid_magnet_input_is_safe_to_try_next_candidate(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        source.resolved_by_title[source.items[0].title] = ResolvedDownload("magnet", "not-a-magnet")
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles, [item.title for item in source.items])
        backend.assert_called_once()
        admission = self.admissions(subscription_id)[0]
        self.assertEqual((admission["status"], admission["request_id"]), ("failed", None))
        self.assertEqual(admission["error"], HttpInvalidResponse.default_public_message)

    def test_invalid_torrent_input_is_safe_to_try_next_candidate(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        source.resolved_by_title[source.items[0].title] = ResolvedDownload("torrent", b"not-a-torrent")
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles, [item.title for item in source.items])
        backend.assert_called_once()
        first = self.admissions(subscription_id)[0]
        self.assertEqual((first["status"], first["request_id"]), ("failed", None))
        self.assertEqual(first["error"], "资源下载数据无效")

    def test_first_accepted_candidate_never_tries_second_candidate(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_called_once()
        self.assertEqual(len(self.admissions(subscription_id)), 1)
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)

    def test_later_episode_rejection_keeps_accepted_count_on_failed_run_and_notice(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", episode_count=3, failures=())
        send = self.capture_notifications(subscription_id)
        backend.side_effect = [
            {"ok": True, "task_id": "offline-qb"},
            {"ok": False, "error": "definite backend rejection"},
        ]
        service = MediaSubscriptionService()
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(service.check_subscription(subscription_id))
        self.assertEqual(raised.exception.code, "download_failed")
        self.assertEqual(source.resolve_titles, [source.items[0].title, source.items[2].title])
        self.assertEqual([(row["episode"], row["status"]) for row in self.admissions(subscription_id)],
                         [(1, "submitted"), (2, "failed")])
        run = service.list_runs(subscription_id=subscription_id)[0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["payload"].get("auto_submitted"), 1)
        self.assertEqual(service.get_subscription(subscription_id)["result"], {})
        send.assert_called_once()
        self.assertIn(("已提交", "1 项"), send.call_args.args[0].fields)
        self.assertEqual(backend.call_count, 2)

    def test_restart_between_episodes_preserves_only_confirmed_download_progress(self):
        subscription_id, _source, _indexer, backend = self.scenario("tv", episode_count=3, failures=())
        send = self.capture_notifications(subscription_id)
        service = MediaSubscriptionService()
        search = media_subscriptions._subscription_search_request

        class Interrupted(BaseException):
            pass

        def stop_at_second_episode(*args, **kwargs):
            if kwargs.get("episode") == 2:
                raise Interrupted
            return search(*args, **kwargs)

        with (
            patch.object(media_subscriptions, "_subscription_search_request", stop_at_second_episode),
            self.assertRaises(Interrupted),
        ):
            asyncio.run(service.check_subscription(subscription_id))
        backend.assert_called_once()
        send.assert_not_called()
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET updated_at='2000-01-01 00:00:00' WHERE id=?", (subscription_id,))
        db.init_db()
        self.assertEqual(media_subscriptions_repo.recover_stale_media_subscription_checks(), 1)
        self.assertTrue(drain_media_subscription_notifications())
        send.assert_called_once()
        self.assertIn(("已提交", "1 项"), send.call_args.args[0].fields)
        run = service.list_runs(subscription_id=subscription_id)[0]
        self.assertEqual((run["status"], run["payload"]["auto_submitted"]), ("failed", 1))
        self.assertNotIn("missing_count", run["payload"])
        self.assertEqual(self.request_count(), 1)

    def test_bound_backend_rejection_does_not_try_next_candidate_or_episode(self):
        subscription_id, source, _indexer, backend = self.scenario(
            "tv", episode_count=13, failures=tuple(range(4, 26)),
        )
        backend.side_effect = lambda row, **_: (
            {"ok": False, "error": "definite backend rejection"}
            if row["source_value"] == source.items[0].magnet
            else {"ok": True, "task_id": "offline-qb"}
        )
        admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=True)
        self.assertEqual(len(admissions), 1)
        self.assertEqual(admissions[0]["status"], "failed")
        self.assertTrue(admissions[0]["request_id"])
        request = download_requests_repo.get_download_request(admissions[0]["request_id"])
        assert request is not None
        self.assertEqual((request["status"], request["qb_status"]), ("failed", "failed"))
        self.assertEqual(MediaSubscriptionService().get_subscription(subscription_id)["result"], {})

        # 下一轮应从实际查过的第一集之后继续，覆盖到本轮根本未搜索的第二集。
        self.assertEqual(media_subscriptions_repo.list_due_media_subscriptions(), [])
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET next_check_at=datetime('now','localtime','-1 minute') WHERE id=?",
                (subscription_id,),
            )
        source.resolve_titles.clear()
        backend.reset_mock()
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id, trigger="scheduler"))
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles[0], source.items[2].title)
        backend.assert_called_once()
        self.assertEqual(
            [(row["episode"], row["status"]) for row in self.admissions(subscription_id)[:2]],
            [(1, "failed"), (2, "submitted")],
        )

    def test_unknown_receipt_keeps_bound_admission_and_never_switches_candidate(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        backend.return_value = {
            "ok": False, "failure_code": "qb_outcome_unknown", "outcome_unknown": True,
            "error": "receipt unknown",
        }
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 0)
        self.assertEqual(checked["result"]["auto_review"], 1)
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_called_once()
        admissions = self.admissions(subscription_id)
        self.assertEqual(len(admissions), 1)
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
        request = download_requests_repo.get_download_request(admissions[0]["request_id"])
        assert request is not None
        self.assertEqual(request["qb_status"], "outcome_unknown")
        self.assertIn(request["status"], {"submitted", "manual_review"})
        candidate = media_subscriptions_repo.get_media_subscription_candidate(admissions[0]["candidate_id"])
        assert candidate is not None
        self.assertEqual(candidate["status"], "submitted")
        self.assert_check_persisted(subscription_id, candidates=2, submitted=0, missing=1)

    def test_exception_from_backend_remains_unknown_not_safe_failure(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        backend.side_effect = HttpInvalidResponse("backend raised after receiving input")
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 0)
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_called_once()
        admission = self.admissions(subscription_id)[0]
        request = download_requests_repo.get_download_request(admission["request_id"])
        assert request is not None
        self.assertEqual(request["qb_status"], "outcome_unknown")
        self.assertIn(request["status"], {"submitted", "manual_review"})
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)

    def test_duplicate_bound_request_stops_candidate_search_without_backend_submit(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        sender = self.capture_notifications(subscription_id)
        existing = download_dispatcher.create_request(
            download_dispatcher.normalize_download_url(source.items[0].magnet),
            "", "", origin="indexer:nyaa",
        )
        request_id = int(existing["id"])
        download_requests_repo.update_download_request(request_id, targets="qb", status="submitted", qb_status="submitted")
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(checked["result"]["auto_submitted"], 0)
        self.assertEqual(checked["result"]["auto_existing"], 1)
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        admissions = self.admissions(subscription_id)
        self.assertEqual(len(admissions), 1)
        self.assertEqual(admissions[0]["request_id"], request_id)
        sender.assert_called_once()
        body = render_event(sender.call_args.args[0])
        self.assertIn("追更已有下载请求", body)
        self.assertNotIn("已自动提交下载", body)

    def test_cancelled_earlier_episode_does_not_stop_auto_submission_for_the_next_episode(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", episode_count=2, failures=())
        previous = download_dispatcher.create_request(
            download_dispatcher.normalize_download_url(source.items[0].magnet),
            "", "", origin="indexer:nyaa",
        )
        request_id = int(previous["id"])
        task_hash = f"{1:040x}"
        download_requests_repo.update_download_request(
            request_id, targets="qb", status="submitted", qb_status="submitted", qb_task_id=task_hash,
        )
        self.assertEqual(download_requests_repo.cancel_qb_download_tracking([task_hash]), [request_id])

        service = MediaSubscriptionService()
        result = asyncio.run(service.check_subscription(subscription_id))["result"]

        self.assertEqual(result["auto_submitted"], 1)
        backend.assert_called_once()
        self.assertEqual(source.resolve_titles, [source.items[0].title, source.items[2].title])
        original = download_requests_repo.get_download_request(request_id)
        assert original is not None
        self.assertEqual(original["status"], "cancelled")
        active, = media_subscriptions_repo.list_active_media_download_admissions(subscription_id)
        self.assertEqual((active["season"], active["episode"], active["request_status"]), (1, 2, "submitted"))
        repeated = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual((repeated["auto_submitted"], repeated["inflight_count"]), (0, 1))
        self.assertEqual([item["episode"] for item in repeated["missing"]], [1])
        backend.assert_called_once()
        self.assertEqual(self.request_count(), 2)
        runs = media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)
        self.assertEqual([run["status"] for run in runs], ["missing", "missing"])

    def test_selected_season_check_excludes_previous_season_delivery(self):
        subscription_id, _source, _indexer, backend = self.scenario("tv", failures=())
        self.enterContext(patch.object(media_subscriptions, "_tmdb_detail", return_value={
            "name": "Candidate Series", "original_name": "Candidate Series",
            "seasons": [{"season_number": 1}, {"season_number": 2}],
        }))
        self.enterContext(patch.object(media_subscriptions, "inspect_series_episode_sources", return_value=[{
            "server_type": "jellyfin", "status": "ready", "episodes": [(2, 1)],
        }]))
        service = MediaSubscriptionService()
        service.update_subscription(subscription_id, {"monitor_mode": "selected", "seasons": [1, 2]})
        first = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual((first["expected_count"], first["local_count"], first["auto_submitted"]), (2, 1, 1))
        active, = media_subscriptions_repo.list_active_media_download_admissions(subscription_id)
        request_id = int(active["request_id"])
        self.assertEqual(active["season"], 1)
        service.update_subscription(subscription_id, {"seasons": [2]})

        for status in ("downloading", "manual_review"):
            with self.subTest(status=status):
                download_requests_repo.update_download_request(request_id, status=status, qb_status=status)
                preview = asyncio.run(service.preview_subscription_updates(subscription_id))
                checked = asyncio.run(service.check_subscription(subscription_id))["result"]
                for result in (preview, checked):
                    self.assertEqual((result["expected_count"], result["local_count"], result["missing_count"]), (1, 1, 0))
                    self.assertEqual((result["status"], result["inflight_count"], result.get("review_request_ids", [])),
                                     ("satisfied", 0, []))
                still_active, = media_subscriptions_repo.list_active_media_download_admissions(subscription_id)
                self.assertEqual((still_active["request_id"], still_active["request_status"]), (request_id, status))

        service.update_subscription(subscription_id, {"seasons": [1, 2]})
        widened = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual((widened["status"], widened["review_request_ids"]), ("inconclusive", [request_id]))
        service.update_subscription(subscription_id, {"monitor_mode": "future", "seasons": []})
        future = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual((future["status"], future["expected_count"], future.get("review_request_ids", [])),
                         ("satisfied", 0, []))
        backend.assert_called_once()

    def test_reused_pending_request_counts_its_first_backend_submission(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        existing = download_dispatcher.create_request(
            download_dispatcher.normalize_download_url(source.items[0].magnet),
            "", "", origin="indexer:nyaa",
        )
        result = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))["result"]
        self.assertEqual((result["auto_submitted"], result.get("auto_existing", 0)), (1, 0))
        request = download_requests_repo.get_download_request(int(existing["id"]))
        assert request is not None
        self.assertEqual(request["status"], "submitted")
        self.assertEqual(self.request_count(), 1)
        backend.assert_called_once()

    def test_concurrent_placeholder_does_not_count_as_submitted_and_released_admission_can_retry(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        sender = self.capture_notifications(subscription_id, level="essential")
        media_key = "tmdb:86034:movie"
        previous_id, = seed_media_subscription_candidates(
            subscription_id, media_key, season=None, episode=None,
            candidates=[{"result_id": "previous-candidate", "download_state": "ready"}],
            expires_at="2099-01-01 00:00:00",
        )
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert row is not None
        search = source.search

        async def search_after_other_operation_claims(request):
            admission = media_subscriptions_repo.claim_media_download_admission(
                media_key=media_key, tmdb_id="86034", media_type="movie",
                subscription_id=subscription_id, candidate_id=previous_id,
                season=None, episode=None, subscription_revision=row["revision"],
            )
            self.assertGreater(admission or 0, 0)
            return await search(request)

        service = MediaSubscriptionService()
        with patch.object(source, "search", side_effect=search_after_other_operation_claims):
            result = asyncio.run(service.check_subscription(subscription_id))["result"]
        self.assertEqual((result["auto_submitted"], self.request_count()), (0, 0))
        self.assertEqual(result["auto_pending"], 1)
        backend.assert_not_called()
        self.assertEqual(source.resolve_titles, [])
        sender.assert_not_called()
        admission, = self.admissions(subscription_id)
        self.assertEqual((admission["status"], admission["request_id"]), ("claimed", None))

        self.assertTrue(media_subscriptions_repo.fail_unbound_media_download_admission(
            admission["id"], "前一操作提交前失败",
        ))
        with patch.object(notification_policy, "notification_level", return_value="standard"):
            retried = asyncio.run(service.check_subscription(subscription_id, trigger="retry"))["result"]
        self.assertEqual((retried["auto_submitted"], self.request_count()), (1, 1))
        backend.assert_called_once()
        sender.assert_called_once()
        self.assertIn("追更已自动提交下载", render_event(sender.call_args.args[0]))

    def test_failed_historical_request_creates_successor_before_marking_candidate_submitted(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        existing = download_dispatcher.create_request(
            download_dispatcher.normalize_download_url(source.items[0].magnet),
            "", "", origin="indexer:nyaa",
        )
        request_id = int(existing["id"])
        download_requests_repo.update_download_request(request_id, targets="qb", status="failed", qb_status="failed", error="历史下载失败")
        checked = asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        backend.assert_called_once()
        self.assertEqual(checked["result"]["auto_submitted"], 1)
        candidates = media_subscriptions_repo.list_media_subscription_candidates(subscription_id, statuses=("available", "submitted"))
        submitted = [row for row in candidates if row["status"] == "submitted"]
        self.assertEqual(len(submitted), 1)
        successor = download_requests_repo.get_download_request(submitted[0]["request_id"])
        previous = download_requests_repo.get_download_request(request_id)
        assert successor is not None and previous is not None
        self.assertNotEqual(successor["id"], previous["id"])
        self.assertEqual((previous["status"], successor["status"]), ("failed", "submitted"))
        admissions = media_subscriptions_repo.list_active_media_download_admissions(subscription_id)
        self.assertEqual(len(admissions), 1)
        self.assertEqual(admissions[0]["request_id"], successor["id"])

    def test_lost_public_result_after_backend_acceptance_does_not_switch_source(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        # 故障注入在受理后的展示映射；使用真实创建 / 准入绑定 / 后端提交。
        with patch.object(downloads, "public_dispatch_summary", side_effect=HttpInvalidResponse("late failure")):
            admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=True)
        self.assertEqual(len(admissions), 1)
        self.assertTrue(admissions[0]["request_id"])
        get_download_request_result = download_requests_repo.get_download_request(admissions[0]["request_id"])
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result["status"], "submitted")
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)

    def test_unclassified_unbound_creation_error_does_not_switch_source(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        # request_id=0 且 CAS 成功仍不充分：创建阶段的兜底错误没有提交前证明。
        with patch.object(downloads, "create_request", side_effect=RuntimeError("creation fault")):
            admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=False)
        self.assertEqual([(row["status"], row["request_id"]) for row in admissions], [("failed", None)])

    def test_pre_submission_marker_cannot_release_a_concurrently_bound_request(self):
        subscription_id, source, _indexer, backend = self.scenario()
        bound_ids = []

        def bind_before_resolver_failure(item):
            admission = self.admissions(subscription_id)[0]
            # 模拟竞争方已经到达提交边界，实际绑定仍须先原子认领。
            self.assertTrue(media_subscriptions_repo.begin_media_download_dispatch(
                admission["id"], subscription_id=subscription_id,
                subscription_revision=admission["subscription_revision"],
            ))
            created = download_dispatcher.create_request(
                download_dispatcher.normalize_download_url(item.magnet),
                "", "", origin="indexer:nyaa", admission_id=admission["id"],
            )
            bound_ids.append(int(created["id"]))

        source.before_resolve = bind_before_resolver_failure
        admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=False)
        self.assertEqual(len(admissions), 1)
        self.assertEqual(admissions[0]["request_id"], bound_ids[0])
        self.assertEqual(admissions[0]["status"], "dispatching")
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)

    def test_pre_submission_marker_requires_successful_unbound_release_cas(self):
        subscription_id, source, _indexer, backend = self.scenario()

        def change_admission_before_failure(_item):
            admission = self.admissions(subscription_id)[0]
            media_subscriptions_repo.update_media_download_admission(admission["id"], status="completed", completed_at=db.now())

        source.before_resolve = change_admission_before_failure
        admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=False)
        self.assertEqual([(row["status"], row["request_id"]) for row in admissions], [("completed", None)])

    def test_revision_changed_during_resolver_failure_cancels_instead_of_switching(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", episode_count=2)
        source.before_resolve = lambda _item: media_subscriptions_repo.update_media_subscription_config(subscription_id, action="confirm", status="new")
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(raised.exception.code, "cancelled")
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert row is not None
        self.assertEqual((row["action"], row["revision"], row["status"]), ("confirm", 2, "new"))
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "cancelled")
        self.assertEqual(row["result_json"], "{}")

    def test_stop_event_during_resolver_failure_cancels_instead_of_switching(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", episode_count=2)
        cancel_event = threading.Event()
        source.before_resolve = lambda _item: cancel_event.set()
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id, cancel_event=cancel_event))
        self.assertEqual(raised.exception.code, "cancelled")
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "cancelled")
        self.assertEqual(media_subscriptions_repo.list_active_media_download_admissions(subscription_id), [])

    def test_async_cancellation_from_resolver_exits_without_switching(self):
        subscription_id, source, _indexer, backend = self.scenario("tv", episode_count=2)

        def cancel_resolver(_item):
            raise asyncio.CancelledError()

        source.before_resolve = cancel_resolver
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "cancelled")
        self.assertEqual(media_subscriptions_repo.list_active_media_download_admissions(subscription_id), [])

    def test_failed_batch_persists_rotation_and_next_check_reaches_episode_thirteen(self):
        subscription_id, source, _indexer, backend = self.scenario(
            "tv", episode_count=13, failures=tuple(range(24)),
        )
        service = MediaSubscriptionService()
        first = asyncio.run(service.check_subscription(subscription_id))
        self.assertEqual(first["result"]["auto_submitted"], 0)
        self.assertEqual(len(source.resolve_titles), 24)
        backend.assert_not_called()
        payload = self.assert_check_persisted(subscription_id, candidates=24, submitted=0, missing=13)
        self.assertEqual(payload["_search_rotation"], {"revision": 1, "season": 1, "episode": 12})
        self.assertEqual(media_subscriptions_repo.list_active_media_download_admissions(subscription_id), [])
        self.assertEqual(self.request_count(), 0)
        source.resolve_titles.clear()
        second = asyncio.run(service.check_subscription(subscription_id))
        self.assertEqual(second["result"]["auto_submitted"], 1)
        self.assertEqual(source.resolve_titles[0], source.items[24].title)
        self.assertNotIn(source.items[25].title, source.resolve_titles)
        backend.assert_called_once()
        payload = self.assert_check_persisted(subscription_id, candidates=24, submitted=1, missing=13)
        self.assertEqual(payload["_search_rotation"], {"revision": 1, "season": 1, "episode": 11})
        self.assertEqual(len(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)), 2)

    def test_nonpublic_entry_preserves_resolver_exception_type(self):
        _subscription_id, source, indexer, backend = self.scenario()
        result_id = indexer.result_store.put(replace(source.items[0], result_id=None))
        with self.assertRaises(HttpInvalidResponse):
            asyncio.run(downloads.download_indexer_result(indexer, result_id, "qb"))
        result = asyncio.run(downloads.download_indexer_result_public(indexer, result_id, "qb"))
        self.assertTrue(result["pre_submission_failure"])
        self.assertEqual((result["ok"], result["request_id"], result["duplicate"]), (False, 0, False))
        self.assertNotIn("private upstream", result["error"])
        backend.assert_not_called()

    def test_pause_during_resolver_failure_cancels_round_without_switching(self):
        subscription_id, source, _indexer, backend = self.scenario()
        source.before_resolve = lambda _item: media_subscriptions_repo.update_media_subscription_config(
            subscription_id, enabled=0, status="paused",
        )
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(raised.exception.code, "cancelled")
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        get_media_subscription_result_2 = media_subscriptions_repo.get_media_subscription(subscription_id)
        assert get_media_subscription_result_2 is not None
        self.assertEqual(get_media_subscription_result_2["status"], "paused")
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "cancelled")

    def test_delete_during_resolver_failure_cancels_round_without_switching(self):
        subscription_id, source, _indexer, backend = self.scenario()
        source.before_resolve = lambda _item: media_subscriptions_repo.delete_media_subscription(subscription_id)
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(MediaSubscriptionService().check_subscription(subscription_id))
        self.assertEqual(raised.exception.code, "cancelled")
        self.assertEqual(source.resolve_titles, [source.items[0].title])
        backend.assert_not_called()
        self.assertIsNone(media_subscriptions_repo.get_media_subscription(subscription_id))
        self.assertEqual(media_subscriptions_repo.list_media_subscription_runs(subscription_id=subscription_id)[0]["status"], "cancelled")

    def test_manual_candidate_keeps_error_contract_and_can_be_explicitly_retried(self):
        subscription_id, source, indexer, backend = self.scenario()
        result_id = indexer.result_store.put(replace(source.items[0], result_id=None))
        candidate_id = seed_media_subscription_candidates(
            subscription_id, "tmdb:86034:movie", season=None, episode=None,
            candidates=[{**source.items[0].to_public_dict(), "result_id": result_id}],
            expires_at="2099-01-01 00:00:00",
        )[0]
        service = MediaSubscriptionService()
        with self.assertRaises(MediaSubscriptionError) as raised:
            asyncio.run(service.download_candidate(candidate_id))
        self.assertEqual((raised.exception.code, raised.exception.status_code), ("download_failed", 502))
        self.assertTrue(raised.exception.can_try_next_candidate)
        get_media_subscription_candidate_result = media_subscriptions_repo.get_media_subscription_candidate(candidate_id)
        assert get_media_subscription_candidate_result is not None
        self.assertEqual(get_media_subscription_candidate_result["status"], "available")
        backend.assert_not_called()
        source.fail_titles.clear()
        result = asyncio.run(service.download_candidate(candidate_id))
        self.assertTrue(result["ok"])
        backend.assert_called_once()
        self.assertEqual(len(self.admissions(subscription_id)), 2)

    def test_nonpublic_entry_preserves_invalid_download_data_exception(self):
        _subscription_id, source, indexer, backend = self.scenario(failures=())
        source.resolved_by_title[source.items[0].title] = ResolvedDownload("torrent", b"not-a-torrent")
        result_id = indexer.result_store.put(replace(source.items[0], result_id=None))
        with self.assertRaises(downloads.InvalidDownloadData):
            asyncio.run(downloads.download_indexer_result(indexer, result_id, "qb"))
        result = asyncio.run(downloads.download_indexer_result_public(indexer, result_id, "qb"))
        self.assertEqual((result["pre_submission_failure"], result["error"]), (True, "资源下载数据无效"))
        backend.assert_not_called()

    def test_explicit_request_creation_failure_is_not_resolver_failure(self):
        subscription_id, source, _indexer, backend = self.scenario(failures=())
        with patch.object(downloads, "create_request", return_value={"id": 0, "created": False}):
            admissions = self.assert_failure_stops_round(subscription_id, source, backend, submitted=False)
        self.assertEqual([(row["status"], row["request_id"], row["error"]) for row in admissions],
                         [("failed", None, "下载请求创建失败")])
