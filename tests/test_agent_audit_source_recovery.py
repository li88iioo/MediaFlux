"""A persisted library cursor belongs to the media sources that produced it."""

from unittest.mock import Mock

import pytest

from app import database as db
from app.agent.feature_gate import invalidate_agent_runtime_generation
from app.clients.base import SeriesCandidate, SeriesEpisodeInventory, SeriesSearchResult
from app.modules.agent_jobs_scheduler import AgentJobsScheduler
from app.modules.agent_library_patrol_scheduler import AgentLibraryPatrolScheduler
from app.modules.library_audit_jobs import audit_job, prepare_start_audit, start_audit
from app.modules.library_patrol import patrol_status
from app.modules.media_server_profiles import MediaServerProfile
from tests.support import isolated_test_database
from tests.test_media_library_episode_audit import MediaLibraryEpisodeAuditTests


@pytest.mark.parametrize("changed", [False, True], ids=["same-sources", "switched-library"])
@pytest.mark.parametrize("automatic", [False, True], ids=["manual-audit", "automatic-patrol"])
def test_cold_library_audit_recovers_only_its_own_sources(monkeypatch, automatic, changed):
    old_url, new_url = "https://old-library.invalid", "https://new-library.invalid"
    queried = []

    def client(profile, **_kwargs):
        stub = Mock()
        numbers = [12345, 67890] if profile.url == old_url else [12, 67890]
        stub.list_library_series.return_value = SeriesSearchResult(candidates=[
            SeriesCandidate(f"id-{number}", f"show-{number}", "2026", str(number)) for number in numbers
        ], total=2, truncated=False)

        def inventory(series_id, **_kwargs):
            queried.append((profile.url, series_id))
            return SeriesEpisodeInventory(episodes=[(1, 1)], total=1, truncated=False)

        stub.list_series_episode_inventory.side_effect = inventory
        return stub

    with isolated_test_database():
        settings = {"JELLYFIN_ENABLED": "true", "JELLYFIN_URL": old_url, "JELLYFIN_API_KEY": "fixture",
                    "EMBY_ENABLED": "false", "AGENT_LIBRARY_PATROL_ENABLED": "true",
                    "AGENT_LIBRARY_PATROL_MAX_SERIES": "1", "AGENT_LIBRARY_PATROL_NOTIFY_ENABLED": "false"}
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(MediaServerProfile, "create_client", client)
        monkeypatch.setattr("app.modules.episode_audit.TMDBClient", MediaLibraryEpisodeAuditTests._tmdb_client)
        if not automatic:
            scope = {"owner": "fixture-owner", "as_of": "2026-08-03", "max_series": 1}
            _, expected = prepare_start_audit(**scope)
            job_id = start_audit(**scope, expected_snapshot=expected)["data"]["job_id"]
        scheduler_type = AgentLibraryPatrolScheduler if automatic else AgentJobsScheduler

        def report():
            return (patrol_status() if automatic else audit_job(owner=scope["owner"], job_id=job_id))["data"]

        assert scheduler_type().run_once() == 1
        assert queried == [(old_url, "id-12345")]
        if changed:
            monkeypatch.setenv("JELLYFIN_URL", new_url)
        invalidate_agent_runtime_generation(changed_keys={"JELLYFIN_URL"} if changed else {"AGENT_LIBRARY_PATROL_INTERVAL_HOURS"})
        db.init_db()
        scheduler = scheduler_type()
        if isinstance(scheduler, AgentLibraryPatrolScheduler):
            scheduler.reload()
        assert scheduler.run_once() == 1
        if not changed:
            assert queried == [(old_url, "id-12345"), (old_url, "id-67890")]
            assert report()["checked_series_count"] == 2
            assert any(item["tmdb_id"] == "12345" for item in report()["findings"])
            return

        assert queried == [(old_url, "id-12345")]
        if automatic:
            assert report()["cycle_checked_series_count"] == 0
            assert scheduler.run_once() == scheduler.run_once() == 1
            assert queried == [(old_url, "id-12345"), (new_url, "id-12"), (new_url, "id-67890")]
            assert report()["checked_series_count"] == 2
            assert not any(item["tmdb_id"] == "12345" for item in report()["findings"])
        else:
            assert report()["task_status"] == "failed"
            assert "重新开始全库审计" in report()["summary"]
            assert not report()["coverage_complete"]
