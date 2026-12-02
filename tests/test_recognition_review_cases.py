"""长组保持一个确认快照，分块建议不能变成部分写授权。"""
from __future__ import annotations

import copy
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import database as db
from app.clients.tmdb import TMDBReadBudgetExceeded, current_tmdb_read_budget
from app.discovery.models import ProviderRateLimited
from app.modules import agent_recognition_review as review
from app.modules import episode_research_service as service
from app.modules import organize_confirmation_batches as batches
from app.modules import organize_confirmations as confirmations
from app.modules.episode_research import EpisodeEvidenceReader, EpisodeResearchError, normalize_case
from app.modules.recognition_review_cases import review_long_case
from tests.support import IsolatedDatabaseTestCase
from tests.test_agent_recognition_review import _FakeScraper, _review_payload
from tests.test_episode_research_validation import EvidenceClient, GROUP_ID, case_payload
from tests.test_recognition_review_evidence import _model, _season


class _LongScraper(_FakeScraper):
    def get_detail(self, tmdb_id, media_type, *, force_refresh=False):
        return {**super().get_detail(tmdb_id, media_type, force_refresh=force_refresh),
                "number_of_episodes": 820, "number_of_seasons": 2,
                "seasons": [{"season_number": season, "episode_count": 410} for season in (1, 2)]}

    def get_tv_season_detail(self, tmdb_id, season_number, *, force_refresh=False):
        return _season(season_number, range(1, 411))


def _long_payload(count=81):
    payload = _review_payload()
    payload.update(_confirmation_batch="long-case", review_only=True)
    payload["files"] = [{**payload["files"][0], "file_id": f"file-{index}", "season": index // 410 + 1,
                         "episode": index % 410 + 1, "name": f"测试动画.S{index // 410 + 1:02d}E{index % 410 + 1:03d}.mkv"}
                        for index in range(count)]
    return payload


class LongRecognitionCaseTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(review.feature_gate, "recognition_review_enabled", return_value=True))
        self.enterContext(patch.object(service, "episode_research_enabled", return_value=False))
        self.enterContext(patch("app.modules.recognition.formats.active_rules", return_value=[]))
        self.enterContext(patch.object(review.ProviderSettings, "from_config", return_value=SimpleNamespace(model="offline", timeout_seconds=2)))
        self.model = self.enterContext(patch.object(review, "OpenAICompatibleModelAdapter", side_effect=lambda _settings: _model()))
        self.scraper = _LongScraper()
        self.addCleanup(self.scraper.close)
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))

    def test_eighty_one_files_finish_as_one_case_only_after_complete_fresh_verification(self):
        payload = _long_payload()
        first = review.review_confirmation_payload(payload, discovery_scraper=self.scraper)
        self.assertFalse(first.approved)
        self.assertEqual(first.wait_kind, "continuation")
        self.assertEqual(first.continuation["next_index"], 80)
        second = review.review_confirmation_payload(payload, checkpoint=first.continuation, discovery_scraper=self.scraper)
        self.assertTrue(second.approved)
        self.assertEqual([row["file_index"] for row in second.file_validation], list(range(81)))
        self.assertIs(second.continuation["complete"], True)
        self.assertEqual(second.continuation["chunks"], 2)

    def test_cross_chunk_duplicate_target_and_snapshot_changes_cannot_approve(self):
        for change, reason in (("position", "case_position_conflict"), ("snapshot", "case_snapshot_changed"), ("file_id", "case_duplicate_file")):
            payload = _long_payload()
            if change == "position":
                payload["files"][-1].update(episode=1, name="测试动画.S01E001.mkv")
            first = review_long_case(payload, discovery_scraper=self.scraper)
            if change == "snapshot":
                payload["files"][0]["size"] += 1
            if change == "file_id":
                payload["files"][-1]["file_id"] = payload["files"][0]["file_id"]
            result = review_long_case(payload, checkpoint=first.continuation, discovery_scraper=self.scraper)
            self.assertFalse(result.approved)
            self.assertEqual(result.reason_code, reason)

    def test_final_refresh_retries_only_temporary_failure_and_keeps_provider_delay(self):
        payload = _long_payload()
        first = review_long_case(payload, discovery_scraper=self.scraper)
        original = self.scraper.get_tv_season_detail
        for failure, expected in (
            ("missing_episode", ("episode_boundary_unverified", False, 0)),
            ("rate_limited", ("tmdb_unavailable", True, 180)),
            ("deadline", ("research_timeout", True, 60)),
            ("requests", ("tmdb_request_budget", False, 0)),
        ):
            with self.subTest(failure=failure):
                def read(tmdb_id, season, *, force_refresh=False):
                    budget = current_tmdb_read_budget()
                    assert budget is not None
                    if not force_refresh and budget.max_requests < 64:
                        return original(tmdb_id, season)
                    if failure == "missing_episode":
                        return _season(season, range(1, 81))
                    if failure == "rate_limited":
                        error = ProviderRateLimited("temporary", retry_after=180)
                        self.scraper._remember_tmdb_failure(
                            self.scraper._season_detail_failure_cache, (tmdb_id, season), "temporary", error=error,
                        )
                    else:
                        if failure == "requests":
                            budget.requests = budget.max_requests
                        now = budget.deadline_at if failure == "deadline" else time.monotonic()
                        with self.assertRaises(TMDBReadBudgetExceeded):
                            budget.reserve(now=now, deadline_at=budget.deadline_at)
                    return {}

                with patch.object(self.scraper, "get_tv_season_detail", side_effect=read):
                    result = review_long_case(payload, checkpoint=first.continuation, discovery_scraper=self.scraper)
                self.assertEqual((result.reason_code, result.retryable, result.retry_after_seconds), expected)
                if result.retryable:
                    self.assertEqual(result.continuation["next_index"], 80)

    def test_more_than_ten_windows_survive_daily_budget_wait_without_restarting(self):
        payload = _long_payload(801)
        clock = datetime.now().replace(hour=23, minute=58, second=0, microsecond=0)
        with patch.object(db, "now", side_effect=lambda: clock.isoformat(sep=" ")):
            checkpoint = None
            for _ in range(10):
                result = review_long_case(payload, checkpoint=checkpoint, discovery_scraper=self.scraper)
                self.assertEqual(result.wait_kind, "continuation")
                checkpoint = result.continuation
            assert checkpoint is not None
            self.assertEqual(checkpoint["next_index"], 800)
            with patch.object(review, "_review_async", new=AsyncMock(return_value=review.RecognitionReviewDecision(
                    status="abstained", reason_code="research_daily_budget", retryable=True,
                    retry_after_seconds=120, wait_kind="daily_budget"))):
                waiting = review_long_case(payload, checkpoint=checkpoint, discovery_scraper=self.scraper)
            self.assertEqual(waiting.continuation["next_index"], 800)
            clock += timedelta(minutes=3)
            done = review_long_case(payload, checkpoint=waiting.continuation, discovery_scraper=self.scraper)
        self.assertTrue(done.approved)
        self.assertEqual(len(done.file_validation), 801)
        self.assertEqual(done.continuation["chunks"], 11)


def _long_research_fixture():
    payload = case_payload()
    payload.update(directory="/Fixture Show", identity="Fixture Show", review_only=True,
                   reason="文件集号超出 TMDB 记录范围")
    payload["files"] = [{"file_id": f"file-{number}", "name": f"Fixture.Show.S01E{number:02d}.mkv",
                         "season": 1, "episode": number, "size": 1024} for number in range(1, 82)]
    client = EvidenceClient()
    regular = [{"id": 1000 + number, "season_number": 1, "episode_number": number, "name": f"Episode {number}", "air_date": "2018-01-01"}
               for number in range(1, 71)]
    special = [{"id": 1070 + number, "season_number": 0, "episode_number": number, "name": f"Special {number}", "air_date": "2018-01-01"}
               for number in range(1, 12)]
    client.data["/tv/100"]["seasons"] = [{"season_number": 1, "episode_count": 70}, {"season_number": 0, "episode_count": 11}]
    client.data["/tv/100/season/1"]["episodes"] = regular
    client.data["/tv/100/season/0"]["episodes"] = special
    client.data[f"/tv/episode_group/{GROUP_ID}"]["groups"] = [{"order": 1, "episodes": [
        {**row, "order": index} for index, row in enumerate([*regular, *special])]}]
    client.data["/tv/100/episode_groups"]["results"][0]["episode_count"] = 81
    return payload, client


class LongEpisodeResearchTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("app.modules.recognition.formats.active_rules", return_value=[]))
        self.enterContext(patch.object(review.feature_gate, "recognition_review_enabled", return_value=True))
        self.enterContext(patch.object(service, "episode_research_enabled", return_value=True))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))

    def test_complete_release_proof_uses_full_frozen_coverage_not_only_first_eighty(self):
        payload, client = _long_research_fixture()
        window = {**payload, "files": payload["files"][:80]}
        for include_coverage in (False, True):
            case = normalize_case(window, coverage_payload=payload if include_coverage else None)
            reader = EpisodeEvidenceReader(case, client=client)
            try:
                reader.inspect_candidate(0)
                reader.list_groups(0)
                reader.read_group(0, GROUP_ID)
                if include_coverage:
                    proposal = reader.validate(0, GROUP_ID)
                    self.assertEqual(len(proposal["mappings"]), 80)
                    self.assertEqual(proposal["proof_kind"], "complete_release")
                else:
                    with self.assertRaises(EpisodeResearchError):
                        reader.validate(0, GROUP_ID)
            finally:
                reader.close()
        changed = copy.deepcopy(payload)
        changed["files"][-1]["episode"] = 80
        changed["files"][-1]["name"] = "Fixture.Show.S01E80.mkv"
        with self.assertRaises(EpisodeResearchError) as caught:
            normalize_case(window, coverage_payload=changed)
        self.assertEqual(caught.exception.code, "duplicate_source_position")

    def test_composite_research_receipt_revalidates_last_file_and_whole_snapshot(self):
        payload, source_client = _long_research_fixture()
        native_research = service.research_confirmation_episodes
        async def runner(_payload, *, reader):
            reader.inspect_candidate(0)
            reader.list_groups(0)
            reader.read_group(0, GROUP_ID)
            return {"status": "verified", "proposal": reader.validate(0, GROUP_ID), "reason_code": "episode_group_proven"}
        def client_factory(*args, **kwargs):
            client = EvidenceClient()
            client.data = copy.deepcopy(source_client.data)
            return client
        with patch("app.modules.episode_research.TMDBClient", side_effect=client_factory), \
                patch.object(service, "research_confirmation_episodes", side_effect=lambda value, **kwargs: native_research(value, runner=runner, **kwargs)):
            first = review_long_case(payload)
            self.assertEqual(first.continuation["next_index"], 80)
            final = review_long_case(payload, checkpoint=first.continuation)
            self.assertTrue(final.approved, final.reason_code)
            assert final.episode_research_receipt is not None
            self.assertEqual(final.episode_research_receipt["kind"], "chunked")
            audit = final.audit_payload()
            row = {"payload_json": json.dumps(payload), "review_result_json": json.dumps(audit), "review_status": "approved"}
            preview = batches._episode_mappings(row, 0)
            self.assertEqual(len(preview), 81)
            self.assertEqual((preview[-1]["target_season"], preview[-1]["target_episode"]), (0, 11))
            with self.assertRaises(EpisodeResearchError):
                batches._episode_mappings(row, 1)
            for key, value in (("snapshot", "changed"), ("target_episode", 10)):
                with self.subTest(changed_last_mapping=key):
                    changed_audit = copy.deepcopy(audit)
                    changed_audit["file_validation"][-1][key] = value
                    with self.assertRaises(EpisodeResearchError):
                        batches._episode_mappings({**row, "review_result_json": json.dumps(changed_audit)}, 0)
            for key, value in (("start", False), ("start", 0.0), ("end", 80.0), ("receipt", [])):
                with self.subTest(invalid_part=key, value=value):
                    changed_audit = copy.deepcopy(audit)
                    changed_audit["episode_research_receipt"]["parts"][0][key] = value
                    with self.assertRaises(EpisodeResearchError):
                        batches._episode_mappings({**row, "review_result_json": json.dumps(changed_audit)}, 0)
            with patch("app.repositories.episode_research.get_episode_research_cache", return_value=None):
                with self.assertRaises(EpisodeResearchError) as expired:
                    batches._episode_mappings(row, 0)
                self.assertEqual(expired.exception.code, "research_evidence_expired")
            validated = service.revalidate_episode_research_receipt(payload, final.episode_research_receipt)
            self.assertEqual(len(validated["mappings"]), 81)
            self.assertEqual(validated["mappings"][-1]["target_episode"], 11)
            changed = copy.deepcopy(payload)
            changed["files"][-1]["size"] += 1
            with self.assertRaises(EpisodeResearchError) as caught:
                service.revalidate_episode_research_receipt(changed, final.episode_research_receipt)
            self.assertEqual(caught.exception.code, "research_case_changed")
            source_client.data["/tv/100/season/0"]["episodes"][-1]["id"] += 1
            with self.assertRaises(EpisodeResearchError):
                service.revalidate_episode_research_receipt(payload, final.episode_research_receipt)

    def test_unverified_research_audit_keeps_manual_identity_choice_without_mapping(self):
        row = {"review_result_json": json.dumps({"entry_mode": "episode_research", "candidate_index": None})}
        for status in ("pending", "waiting", "running", "abstained", "failed", "cancelled"):
            with self.subTest(status=status):
                self.assertEqual(batches._episode_mappings({**row, "review_status": status}, 0), [])
        with self.assertRaises(confirmations.DirectoryScrapeConflictError):
            batches._episode_mappings({**row, "review_status": "approved"}, 0)

    def test_four_sparse_windows_share_one_fresh_eighteen_season_catalog(self):
        payload, source = _long_research_fixture()
        def story(number):
            words = "zero one two three four five six seven eight nine".split()
            return "Story of star " + " ".join(words[int(digit)] for digit in str(number))
        payload["files"] = [{"file_id": f"file-{number}", "name": f"Fixture.Show.S01E{number}.{story(number).replace(' ', '.')}.mkv",
                             "season": 1, "episode": number, "size": 1024} for number in range(600, 841)]
        source.data["/tv/100"]["seasons"] = [{"season_number": season, "episode_count": 50} for season in range(18)]
        episodes = []
        for season in range(18):
            rows = [{"id": 1000 + number, "season_number": season, "episode_number": ordinal,
                     "name": story(number), "air_date": "2018-01-01"}
                    for ordinal, number in enumerate(range(season * 50 + 1, season * 50 + 51), 1)]
            source.data[f"/tv/100/season/{season}"] = {"season_number": season, "episodes": rows}
            episodes.extend(rows)
        source.data["/tv/100/episode_groups"]["results"][0]["episode_count"] = 900
        source.data[f"/tv/episode_group/{GROUP_ID}"]["groups"] = [{"order": 1, "episodes": [
            {**row, "order": index} for index, row in enumerate(episodes)]}]
        clients = []
        native_research = service.research_confirmation_episodes
        def factory(*args, **kwargs):
            client = EvidenceClient()
            client.data = copy.deepcopy(source.data)
            clients.append(client)
            return client
        async def runner(_payload, *, reader):
            reader.inspect_candidate(0)
            reader.list_groups(0)
            reader.read_group(0, GROUP_ID)
            return {"status": "verified", "proposal": reader.validate(0, GROUP_ID), "reason_code": "episode_group_proven"}
        with patch("app.modules.episode_research.TMDBClient", side_effect=factory), \
                patch.object(service, "research_confirmation_episodes", side_effect=lambda value, **kwargs: native_research(value, runner=runner, **kwargs)):
            checkpoint = None
            for number in range(4):
                result = review_long_case(payload, checkpoint=checkpoint)
                if number < 3:
                    self.assertEqual(result.wait_kind, "continuation", f"window {number}: {result.reason_code}")
                    checkpoint = result.continuation
            self.assertTrue(result.approved, result.reason_code)
            assert result.episode_research_receipt is not None
            clients.clear()
            proof = service.revalidate_episode_research_receipt(payload, result.episode_research_receipt)
            self.assertEqual(len(proof["mappings"]), 241)
            self.assertEqual(sum(len(client.requests) for client in clients), 21)
            source.data["/tv/100/season/16"]["episodes"][39]["name"] = "Changed last-file evidence"
            with self.assertRaises(EpisodeResearchError):
                service.revalidate_episode_research_receipt(payload, result.episode_research_receipt)
