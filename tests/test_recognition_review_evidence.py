"""复审使用真实解析、元数据边界与同批证据复用，不依赖模型自报置信度。"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from requests import Response

from app import database as db
from app.agent.kernel.model import ModelEvent, ModelEventType
from app.agent.kernel.provider_model import ModelProviderError, ProviderFailure
from app.clients.tmdb import TMDBClient
from app.discovery.models import (
    ProviderAuthenticationError,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
)
from app.discovery.providers.base import response_json
from app.modules import agent_recognition_review as review
from app.modules.recognition_review_evidence import (
    project_tmdb_season,
    source_candidate_evidence,
)
from app.modules.scraper import TMDBScraper
from tests.support import FakeJsonResponse, IsolatedDatabaseTestCase
from tests.test_agent_recognition_review import (
    _review_payload,
    _ScriptedModel,
    _tool_round,
)


def _model(*, decision: str = "approve", reason_code: str = "evidence_consistent", index: int = 0) -> _ScriptedModel:
    return _ScriptedModel([
        _tool_round("case", "recognition.inspect_case", {}),
        _tool_round("candidate", "recognition.inspect_candidate", {"candidate_index": index}),
        _tool_round("decision", "recognition.propose_review_decision", {
            "decision": decision, "candidate_index": index, "confidence": 0.98,
            "reason_code": reason_code, "summary": "证据已核对",
        }),
        [ModelEvent(ModelEventType.TEXT_DELTA, text="复核完成。"),
         ModelEvent(ModelEventType.FINISH, finish_reason="stop")],
    ])


def _season(season: int = 1, numbers=(1, 2, 3)) -> dict:
    return {"season_number": season, "name": f"Season {season}", "episodes": [
        {"id": season * 10000 + number, "season_number": season, "episode_number": number,
         "name": f"真实题名 {number}", "air_date": None if number == 3 else "2026-01-03"}
        for number in numbers
    ]}


def _combined_model(*, explicit=False, prepare=True):
    model = _model()
    model.rounds[0] = _tool_round("case", "recognition.inspect_case", {"prepare_tv": prepare})
    if not explicit:
        del model.rounds[1]
    return model


def _case_data(model):
    message = model.requests[1].messages[-1]
    assert message.tool_name == "recognition.inspect_case"
    result = json.loads(message.content)
    assert not result.get("truncated")
    return result["data"]


class ReviewEvidenceTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.settings = SimpleNamespace(model="synthetic-model", timeout_seconds=2)
        self.enterContext(patch.object(review.ProviderSettings, "from_config", return_value=self.settings))
        self.enterContext(patch("app.modules.recognition.formats.active_rules", return_value=[]))

    def _scraper(self, detail: dict | None = None) -> tuple[TMDBScraper, Mock]:
        client = Mock(spec=TMDBClient)
        client.api_key = "offline-testing"
        client.config_error = ""
        detail = detail or {
            "id": 100, "name": "测试动画", "original_name": "Test Animation",
            "first_air_date": "2026-01-03", "media_type": "tv",
            "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 3}],
        }
        client.detail.return_value = deepcopy(detail)
        client.detail_with_alternative_titles.return_value = deepcopy(detail)
        client.tv_season_detail.side_effect = lambda _id, season: _season(season)
        scraper = TMDBScraper(client=client)
        self.addCleanup(scraper.close)
        return scraper, client

    def _run(self, payload: dict, scraper: TMDBScraper, model=None):
        with patch.object(review, "OpenAICompatibleModelAdapter", return_value=model or _model()):
            return asyncio.run(review._review_async(payload, discovery_scraper=scraper))

    def test_candidate_read_supplies_episode_identity_without_extra_model_round(self):
        scraper, client = self._scraper()
        model = _model()
        decision = self._run(_review_payload(), scraper, model)
        self.assertTrue(decision.approved)
        self.assertEqual(decision.tool_calls, 3)
        self.assertEqual(decision.resolution, {"identity": "verified", "position": "verified", "missing_evidence": []})
        client.tv_season_detail.assert_called_once_with("100", 1)
        rendered = str(model.requests)
        self.assertIn("真实题名", rendered)
        self.assertIn("10001", rendered)
        self.assertIn("air_date", rendered)
        client.close.assert_not_called()

    def _multi_season_review(self, seasons: int, model, *, single=False):
        # 真实 TMDBClient 经过生产读预算，只有最外层 HTTP 响应来自本地。
        paths = []

        def respond(url, **kwargs):
            path = url.split("/3/tv/")[1]
            paths.append(path)
            if "/season/" in path:
                return FakeJsonResponse(_season(int(path.rsplit("/", 1)[1])))
            return FakeJsonResponse({
                "id": int(path), "name": "同名旧作" if path == "101" else "测试动画",
                "first_air_date": "2010-01-03" if path == "102" else "2026-01-03",
                "seasons": [
                    {"season_number": n, "episode_count": 3,
                     "air_date": "2010-01-03" if path == "102" else "2026-01-03"}
                    for n in range(1, seasons + 1)
                ],
            })

        http = Mock()
        http.get.side_effect = respond
        client = TMDBClient(api_key="offline", base_url="https://tmdb.invalid/3", proxy_url="", session=http)
        self.addCleanup(client.close)
        scraper = TMDBScraper(client=client)
        self.addCleanup(scraper.close)
        payload = _review_payload()
        if not single:
            payload["evidence_requirements"] = ["episode_position"]
            payload["candidates"] = [{**payload["candidates"][0], "tmdb_id": key} for key in ("101", "102", "100")]
        payload["files"] = [
            {**payload["files"][0], "file_id": f"{season}-{episode}", "season": season, "episode": episode,
             "name": f"测试动画.2026.S{season:02d}E{episode:02d}.mkv"}
            for season in range(1, seasons + 1) for episode in (1, 2)
        ]
        return self._run(payload, scraper, model), paths

    def test_combined_single_tv_review_saves_one_model_round_without_extra_tmdb_reads(self):
        separate, combined = _model(), _combined_model()
        before, baseline = self._multi_season_review(3, separate, single=True)
        after, actual = self._multi_season_review(3, combined, single=True)
        self.assertTrue(before.approved and after.approved)
        self.assertEqual((len(separate.requests), len(combined.requests)), (4, 3))
        self.assertEqual((before.tool_calls, after.tool_calls), (3, 2))
        self.assertEqual(actual, baseline)
        self.assertEqual(actual, ["100", "100", "100/season/1", "100/season/2", "100/season/3"])
        self.assertEqual(before.file_validation, after.file_validation)
        self.assertEqual(before.identity_validation, after.identity_validation)
        self.assertEqual(before.resolution, after.resolution)
        self.assertEqual(len(after.file_validation), 6)
        candidate, = _case_data(combined)["prepared_candidates"]
        self.assertTrue(candidate["verified"])
        self.assertEqual(candidate["tmdb_id"], "100")
        rows = candidate["file_episodes"]
        self.assertEqual([row["file_index"] for row in rows], list(range(6)))
        self.assertEqual([row["id"] for row in rows], [10001, 10002, 20001, 20002, 30001, 30002])
        self.assertEqual((rows[0]["name"], rows[0]["air_date"]), ("真实题名 1", "2026-01-03"))

    def test_evidence_in_the_decision_batch_cannot_authorize_approval(self):
        for mode in ("prepare_tv", "explicit", "required"):
            with self.subTest(mode=mode):
                scraper, client = self._scraper()
                payload = _review_payload()
                if mode == "required":
                    payload["evidence_requirements"] = ["episode_position"]
                explicit = mode == "explicit"
                model = _combined_model(explicit=explicit, prepare=mode == "prepare_tv")
                start = int(explicit)
                evidence, decision = model.rounds[start:start + 2]
                model.rounds[start:start + 2] = [evidence[:-1] + decision]

                result = self._run(payload, scraper, model)

                self.assertEqual(result.status, "abstained")
                self.assertEqual(result.reason_code, "candidate_not_revalidated" if explicit else "case_not_inspected")
                client.tv_season_detail.assert_called_once_with("100", 1)

    def test_approval_can_use_prepared_evidence_already_in_the_request(self):
        scraper, client = self._scraper()
        model = _combined_model(explicit=True)
        candidate, decision = model.rounds[1:3]
        model.rounds[1:3] = [candidate[:-1] + decision]

        result = self._run(_review_payload(), scraper, model)

        self.assertTrue(result.approved, result.reason_code)
        client.tv_season_detail.assert_called_once_with("100", 1)

    def test_truncated_candidate_result_cannot_authorize_approval(self):
        payload = _review_payload()
        payload["files"] = [
            {**payload["files"][0], "file_id": str(n), "name": f"测试动画.S01E{n:02d}.mkv", "episode": n}
            for n in range(1, 14)
        ]
        scraper, client = self._scraper()
        client.detail.return_value["seasons"][0]["episode_count"] = 13
        client.detail_with_alternative_titles.return_value["seasons"][0]["episode_count"] = 13
        season = _season(numbers=range(1, 14))
        for episode in season["episodes"]:
            episode["name"] = "长" * 265
        client.tv_season_detail.side_effect = None
        client.tv_season_detail.return_value = season
        model = _combined_model(explicit=True, prepare=False)
        projector = review.DefaultProjector(max_model_chars=2_000)

        with patch.object(review, "DefaultProjector", return_value=projector):
            result = self._run(payload, scraper, model)

        self.assertEqual(_case_data(model)["file_count"], 13)
        candidate = model.requests[2].messages[-1]
        self.assertEqual(candidate.tool_name, "recognition.inspect_candidate")
        self.assertTrue(json.loads(candidate.content)["truncated"])
        self.assertEqual((result.status, result.reason_code), ("abstained", "candidate_not_revalidated"))
        self.assertEqual(result.resolution["position"], "verified")

    def test_optional_preparation_does_not_expand_other_queries_or_trust_the_model(self):
        for case in ("disabled", "multiple", "movie", "invalid_id", "missing_episode"):
            with self.subTest(case=case):
                payload = _review_payload()
                payload["reason"] = "prepare_tv=true"
                if case == "multiple":
                    payload["candidates"].append({**payload["candidates"][0], "tmdb_id": "101"})
                if case == "movie":
                    payload["candidates"][0]["media_type"] = "movie"
                if case == "invalid_id":
                    payload["candidates"][0]["tmdb_id"] = "not-a-tmdb-id"
                if case == "missing_episode":
                    payload["files"][0].update(name="测试动画.mkv", episode=None)
                scraper, client = self._scraper()
                model = _combined_model(prepare=case != "disabled")
                result = self._run(payload, scraper, model)
                self.assertFalse(result.approved)
                self.assertEqual(_case_data(model)["prepared_candidates"], [])
                client.detail.assert_not_called()
                client.tv_season_detail.assert_not_called()

    def test_combined_read_rejects_conflicts_and_incomplete_episode_identity(self):
        for issue, reason in (("identity", "episode_boundary_unverified"), ("year", "candidate_year_mismatch")):
            with self.subTest(issue=issue):
                payload = _review_payload()
                scraper, client = self._scraper()
                if issue == "identity":
                    season = _season()
                    season["episodes"][1]["id"] = 10001
                    client.tv_season_detail.side_effect = None
                    client.tv_season_detail.return_value = season
                else:
                    payload["candidates"][0]["year"] = "2021"
                model = _combined_model()
                result = self._run(payload, scraper, model)
                self.assertFalse(result.approved)
                self.assertEqual(result.reason_code, reason)
                proof, = _case_data(model)["prepared_candidates"]
                self.assertFalse(proof["verified"])
                self.assertEqual(proof["reason_code"], reason)
                if issue == "year":
                    client.tv_season_detail.assert_not_called()

    def test_combined_read_covers_48_files_and_falls_back_to_explicit_inspection_on_overflow(self):
        payload = _review_payload()
        payload["files"] = [
            {**payload["files"][0], "file_id": str(n), "name": f"测试动画.S01E{n:02d}.mkv", "episode": n}
            for n in range(1, 49)
        ]
        for oversized, explicit in ((False, False), (True, False), (True, True)):
            with self.subTest(oversized=oversized, explicit=explicit):
                season = _season(numbers=range(1, 49))
                if oversized:
                    for episode in season["episodes"]:
                        episode["name"] = "长" * 265
                scraper, client = self._scraper()
                for detail in (client.detail.return_value, client.detail_with_alternative_titles.return_value):
                    detail["seasons"][0]["episode_count"] = 48
                client.tv_season_detail.side_effect = None
                client.tv_season_detail.return_value = season
                model = _combined_model(explicit=explicit)
                result = self._run(payload, scraper, model)
                self.assertEqual(result.approved, not oversized or explicit)
                data = _case_data(model)
                if oversized:
                    self.assertTrue(data["inspect_candidate_required"])
                    self.assertFalse(data["prepared_candidates"])
                else:
                    proof, = data["prepared_candidates"]
                    self.assertEqual([row["id"] for row in proof["file_episodes"]], list(range(10001, 10049)))
                client.tv_season_detail.assert_called_once_with("100", 1)

    def test_identity_conflicts_skip_only_automatic_season_reads(self):
        # 对照组显式补读两个不匹配候选的全部季，重现原有的全量读取工作量。
        exhaustive = _model(index=2)
        exhaustive.rounds[1:2] = [
            [_tool_round(f"season-{index}-{n}", "recognition.inspect_season",
                         {"candidate_index": index, "season": n})[0] for n in (1, 2, 3)]
            + [ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")]
            for index in (0, 1)
        ]
        control, full = self._multi_season_review(3, exhaustive)
        optimized, needed = self._multi_season_review(3, _model(index=2))
        self.assertTrue(control.approved and optimized.approved)
        self.assertEqual(control.file_validation, optimized.file_validation)
        self.assertEqual(len(optimized.file_validation), 6)
        self.assertEqual((len(full), len(needed)), (15, 9))
        self.assertEqual(needed, ["101", "101", "102", "102", "100", "100",
                                  "100/season/1", "100/season/2", "100/season/3"])

    def test_five_seasons_keep_the_last_candidate_inside_the_http_budget(self):
        decision, reads = self._multi_season_review(5, _model(index=2))
        self.assertTrue(decision.approved, decision.reason_code)
        self.assertEqual((decision.candidate_index, len(decision.file_validation), len(reads)), (2, 10, 11))
        for index, reason in enumerate(("candidate_title_mismatch", "candidate_year_mismatch")):
            with self.subTest(index=index):
                rejected, _ = self._multi_season_review(5, _model(index=index))
                self.assertFalse(rejected.approved)
                self.assertEqual(rejected.reason_code, reason)

    def test_season_projection_preserves_sparse_numbers_and_missing_dates(self):
        projected = project_tmdb_season(_season(numbers=(1, 3)), season=1)
        self.assertTrue(projected["identity_complete"])
        self.assertEqual(projected["episode_numbers"], [1, 3])
        self.assertEqual(projected["episodes"][1]["air_date"], "")
        self.assertEqual(projected["episodes"][1]["id"], 10003)

    def test_duplicate_wrong_season_missing_id_or_truncation_never_proves_complete_identity(self):
        malformed = []
        duplicate = _season()
        duplicate["episodes"].append(deepcopy(duplicate["episodes"][0]))
        malformed.append(duplicate)
        wrong = _season()
        wrong["episodes"][0]["season_number"] = 2
        malformed.append(wrong)
        missing = _season()
        missing["episodes"][0].pop("id")
        malformed.append(missing)
        malformed.append(_season(numbers=tuple(range(1, 502))))
        for value in (True, 1.0):
            header = _season()
            header["season_number"] = value
            malformed.append(header)
            row = _season()
            row["episodes"][0]["season_number"] = value
            malformed.append(row)
        for value in malformed:
            with self.subTest(value=list(value)):
                self.assertFalse(project_tmdb_season(value, season=1)["identity_complete"])

    def test_confident_model_cannot_substitute_parent_title_for_unrelated_source(self):
        scraper, _ = self._scraper()
        payload = _review_payload()
        payload["files"][0]["name"] = "另一部动画.S01E01.mkv"
        result = self._run(payload, scraper)
        self.assertFalse(result.approved)
        self.assertEqual(result.reason_code, "source_title_mismatch")
        self.assertEqual(result.resolution["identity"], "conflict")
        self.assertFalse(result.retryable)

    def test_generic_filename_uses_real_parent_title_and_multilingual_alias(self):
        for name in ("S01E01.mkv", "English.Alias.S01E01.mkv"):
            with self.subTest(name=name):
                scraper, client = self._scraper()
                client.detail_with_alternative_titles.return_value["alternative_titles"] = {
                    "results": [{"title": "English Alias", "iso_3166_1": "US"}],
                }
                payload = _review_payload()
                payload["files"][0]["name"] = name
                self.assertTrue(self._run(payload, scraper).approved)

    def test_bare_web_release_review_requires_a_verified_single_season_for_bare_episode(self):
        payload = _review_payload()
        payload["directory"] = "/"
        payload["files"][0].update(
            name="[Echoframe] Lantern Coast - 11 (WEB 1920x1080 AVC AACx2 PGS ViuTV CHT).mkv",
            season=None, episode=11,
        )
        detail = {
            "id": 100, "name": "灯塔海岸", "original_name": "Lantern Coast",
            "first_air_date": "2026-01-03", "media_type": "tv",
        }
        candidate = payload["candidates"][0]
        candidate.update(title=detail["name"], year="2026")
        scraper, _ = self._scraper(detail)
        for case, counts, declared_count, target_season in (
            ("one_regular_season_with_specials", ((0, 2), (1, 13)), 1, 1),
            ("two_regular_seasons", ((1, 13), (2, 0)), 2, None),
            ("incomplete_season_list", ((1, 13),), 2, None),
            ("missing_season_details", (), 1, None),
            ("unpublished_episode_count", ((1, None),), 1, None),
            ("episode_out_of_range", ((1, 10),), 1, None),
        ):
            with self.subTest(case=case):
                evidence = source_candidate_evidence(scraper, payload, candidate, {
                    **detail, "number_of_seasons": declared_count,
                    "seasons": [
                        {"season_number": season, "episode_count": count}
                        for season, count in counts
                    ],
                })
                self.assertEqual(evidence["identity"], "verified")
                row = evidence["files"][0]
                self.assertEqual(row["source_position"], {"season": None, "episode": 11})
                self.assertEqual(row["effective_position"], {"season": target_season, "episode": 11})
                self.assertFalse(row["manual_position"])
                if target_season is not None:
                    self.assertEqual(row["position_evidence"], "single_declared_season")
                    self.assertEqual(evidence["position_reasons"], [])
                else:
                    self.assertEqual(evidence["position"], "unresolved")
                    self.assertEqual(evidence["position_reasons"], ["episode_position_incomplete"])

    def test_exact_marker_year_and_frozen_position_conflicts_are_not_auto_retried(self):
        for name, expected in (
            ("测试动画.S01E01.{tmdb-999}.mkv", "source_tmdb_marker_conflict"),
            ("测试动画.1999.S01E01.mkv", "source_year_mismatch"),
            ("测试动画.S01E02.mkv", "source_position_conflict"),
        ):
            with self.subTest(name=name):
                scraper, client = self._scraper()
                payload = _review_payload()
                payload["files"][0]["name"] = name
                result = self._run(payload, scraper)
                self.assertFalse(result.approved)
                self.assertEqual(result.reason_code, expected)
                self.assertFalse(result.retryable)
                client.tv_season_detail.assert_not_called()

    def test_same_batch_reuses_identity_only_after_rechecking_each_episode(self):
        scraper, client = self._scraper()
        payload = _review_payload()
        payload["_confirmation_batch"] = "synthetic-batch"
        with patch.object(review, "OpenAICompatibleModelAdapter", side_effect=lambda _settings: _model()) as adapter:
            outcomes = []
            for episode in (1, 2, 3, 4):
                current = deepcopy(payload)
                current["files"][0].update(file_id=f"file-{episode}", episode=episode,
                                           name=f"测试动画.S01E{episode:02d}.mkv")
                outcomes.append(asyncio.run(review._review_async(current, discovery_scraper=scraper)))
        self.assertTrue(all(value.approved for value in outcomes[:3]))
        self.assertEqual([value.tool_calls for value in outcomes[:3]], [3, 0, 0])
        self.assertEqual(outcomes[1].entry_mode, "verified_identity_reuse")
        self.assertFalse(outcomes[3].approved)
        self.assertEqual(outcomes[3].reason_code, "episode_boundary_unverified")
        self.assertEqual(adapter.call_count, 2)
        client.tv_season_detail.assert_called_once_with("100", 1)
        client.close.assert_not_called()
        scraper.close()
        self.assertEqual(scraper.recognition_review_identity_cache, {})

    def test_source_snapshot_scope_candidate_and_runtime_changes_require_new_decision(self):
        for change in ("etag", "directory", "candidate", "generation", "model", "metadata"):
            with self.subTest(change=change):
                scraper, client = self._scraper()
                payload = _review_payload()
                payload["_confirmation_batch"] = "synthetic-batch"
                payload["files"][0]["etag"] = "first"
                with patch.object(review, "OpenAICompatibleModelAdapter", side_effect=lambda _settings: _model()) as adapter:
                    self.assertTrue(asyncio.run(review._review_async(payload, discovery_scraper=scraper)).approved)
                    changed = deepcopy(payload)
                    if change == "etag":
                        changed["files"][0]["etag"] = "replacement"
                    elif change == "directory":
                        changed["directory"] = "/另一来源/测试动画"
                    elif change == "candidate":
                        changed["candidates"].append({**changed["candidates"][0], "tmdb_id": "101"})
                    elif change == "model":
                        self.settings.model = "another-model"
                    elif change == "metadata":
                        client.detail.return_value["overview"] = "元数据已更新"
                        client.detail_with_alternative_titles.return_value["overview"] = "元数据已更新"
                        scraper.get_detail("100", "tv", force_refresh=True)
                    with patch.object(review.feature_gate, "current_agent_runtime_generation", return_value=987654 if change == "generation" else review.feature_gate.current_agent_runtime_generation()):
                        asyncio.run(review._review_async(changed, discovery_scraper=scraper))
                self.assertEqual(adapter.call_count, 2)

    def test_abstention_is_not_cached_as_verified_identity(self):
        scraper, _ = self._scraper()
        payload = _review_payload()
        payload["_confirmation_batch"] = "synthetic-batch"
        result = self._run(payload, scraper, _model(decision="abstain", reason_code="timeout"))
        self.assertFalse(result.approved)
        self.assertFalse(result.retryable)
        self.assertEqual(scraper.recognition_review_identity_cache, {})

    def test_year_proof_is_not_reused_for_ambiguous_undated_sibling(self):
        scraper, client = self._scraper()
        first = _review_payload()
        first.update(_confirmation_batch="same-name", directory="/动漫/测试动画 (2026)")
        first["candidates"].append({**first["candidates"][0], "tmdb_id": "101", "year": "2010"})
        second = deepcopy(first)
        second["directory"] = "/动漫/测试动画"
        second["files"][0]["file_id"] = "different-file"
        recent = client.detail.return_value
        former = {
            **recent, "id": 101, "first_air_date": "2010-01-03",
            "seasons": [{**season, "air_date": "2010-01-03"} for season in recent["seasons"]],
        }
        client.detail.side_effect = client.detail_with_alternative_titles.side_effect = (
            lambda tmdb_id, _media_type: recent if tmdb_id == "100" else former
        )
        first_model = _model()
        first_model.rounds.insert(2, _tool_round("competitor", "recognition.inspect_candidate", {"candidate_index": 1}))
        self.assertTrue(self._run(first, scraper, first_model).approved)
        self.assertEqual(len(scraper.recognition_review_identity_cache), 1)

        second_model = _model(decision="abstain")
        result = self._run(second, scraper, second_model)
        self.assertFalse(result.approved)
        self.assertGreater(len(second_model.requests), 0)

    def test_approval_cannot_select_one_of_two_matching_works(self):
        for competitor in ("verified", "not_read", "unavailable", "truncated"):
            with self.subTest(competitor=competitor):
                scraper, client = self._scraper()
                payload = _review_payload()
                if competitor == "truncated":
                    payload["candidate_coverage_incomplete"] = True
                else:
                    payload["candidates"].append({**payload["candidates"][0], "tmdb_id": "101"})
                catalog = client.detail.return_value

                def detail(tmdb_id, _media_type):
                    if competitor == "unavailable" and tmdb_id == "101":
                        return {}
                    return {**catalog, "id": int(tmdb_id)}

                client.detail.side_effect = client.detail_with_alternative_titles.side_effect = detail
                model = _model()
                if competitor in ("verified", "unavailable"):
                    model.rounds.insert(2, _tool_round("competitor", "recognition.inspect_candidate", {"candidate_index": 1}))
                decision = self._run(payload, scraper, model)
                self.assertEqual((decision.status, decision.reason_code), ("abstained", "competing_candidates_unresolved"))
                self.assertIsNone(decision.candidate_index)
                self.assertFalse(decision.identity_validation)

    def test_same_cache_key_rechecks_competitor_before_reusing_identity(self):
        for changed in ("matching_title", "aliases_unavailable"):
            with self.subTest(changed=changed):
                scraper, client = self._scraper()
                first = _review_payload()
                first["_confirmation_batch"] = "same-key"
                first["candidates"].append({**first["candidates"][0], "tmdb_id": "101"})
                second = deepcopy(first)
                second["files"][0]["file_id"] = "different-file"
                recent = client.detail.return_value
                other = {**recent, "id": 101, "name": "另一部动画", "original_name": "Another Show"}

                def detail(tmdb_id, _media_type):
                    return recent if tmdb_id == "100" else other

                client.detail.side_effect = client.detail_with_alternative_titles.side_effect = detail
                first_model = _model()
                first_model.rounds.insert(2, _tool_round("competitor", "recognition.inspect_candidate", {"candidate_index": 1}))
                self.assertTrue(self._run(first, scraper, first_model).approved)
                key, _ = review._identity_reuse_key(second, cast(review.ProviderSettings, self.settings))
                self.assertIn(key, scraper.recognition_review_identity_cache)

                def alias_detail(tmdb_id, media_type):
                    if tmdb_id == "101" and changed == "aliases_unavailable":
                        raise ProviderRateLimited("temporary", retry_after=180)
                    return detail(tmdb_id, media_type)

                if changed == "matching_title":
                    other.update(name=recent["name"], original_name=recent["original_name"])
                self.assertEqual(scraper.get_detail("101", "tv", force_refresh=True)["id"], 101)
                client.detail_with_alternative_titles.side_effect = alias_detail
                next_model = _model(decision="abstain", reason_code="ambiguous_identity")
                next_model.rounds.insert(2, _tool_round("competitor", "recognition.inspect_candidate", {"candidate_index": 1}))
                result = self._run(second, scraper, next_model)
                self.assertFalse(result.approved)
                self.assertEqual(result.reason_code, "ambiguous_identity")
                self.assertGreater(len(next_model.requests), 0)
                self.assertNotIn(key, scraper.recognition_review_identity_cache)

    def test_verified_identity_crosses_box_and_bare_episode_names_but_positions_are_fresh(self):
        scraper, _ = self._scraper()
        payload = _review_payload()
        payload.update(_confirmation_batch="same-work", directory="/动漫/测试动画/BOX 01")
        payload["files"][0].update(name="测试动画 - 01.mkv", season=None)
        with patch.object(review, "OpenAICompatibleModelAdapter", side_effect=lambda _settings: _model()) as adapter:
            first = asyncio.run(review._review_async(payload, discovery_scraper=scraper))
            self.assertTrue(first.approved, first.reason_code)
            second = deepcopy(payload)
            second["directory"] = "/动漫/测试动画/BOX 02"
            second["files"][0].update(file_id="different-file", parent_id="different-box", name="02.mkv", episode=2)
            second["candidates"][0].update(score=0.88, support=48)
            accepted = asyncio.run(review._review_async(second, discovery_scraper=scraper))
            self.assertTrue(accepted.approved, accepted.reason_code)
            self.assertEqual(accepted.entry_mode, "verified_identity_reuse")
            second["files"][0].update(file_id="out-of-range", name="04.mkv", episode=4)
            rejected = asyncio.run(review._review_async(second, discovery_scraper=scraper))
            self.assertFalse(rejected.approved)
            self.assertEqual(adapter.call_count, 2)

    def test_metadata_preserves_retry_after_and_does_not_retry_permanent_or_empty_responses(self):
        for result, retry_delay in (
            (ProviderTimeout("暂时不可用"), 60),
            (ProviderRateLimited("请稍后重试", retry_after=180), 180),
            (ProviderNotConfigured("未配置"), 0),
            (ProviderAuthenticationError("认证失败"), 0),
            ({}, 0), (_season(2), 0),
        ):
            retryable = retry_delay > 0
            with self.subTest(result=type(result).__name__, retryable=retryable):
                scraper, client = self._scraper()
                client.tv_season_detail.side_effect = result if isinstance(result, Exception) else None
                client.tv_season_detail.return_value = result
                outcome = self._run(_review_payload(), scraper)
                self.assertFalse(outcome.approved)
                self.assertEqual(outcome.retryable, retryable)
                self.assertGreaterEqual(outcome.retry_after_seconds, max(0, retry_delay - 1))
                self.assertLessEqual(outcome.retry_after_seconds, retry_delay)
                self.assertEqual(outcome.resolution["identity"], "verified")
                self.assertEqual(outcome.resolution["position"], "unavailable" if retryable else "unresolved")

    def test_real_http_404_allows_season_research_without_breaking_next_case(self):
        scraper, client = self._scraper()
        missing = Response()
        missing.status_code = 404

        def read_season(_tmdb_id, season):
            return response_json(missing) if season in (1, 2, 3) else _season(season)

        client.tv_season_detail.side_effect = read_season
        payload = _review_payload()
        payload["evidence_requirements"] = ["episode_position"]
        result = self._run(payload, scraper)
        self.assertEqual(result.reason_code, "episode_boundary_unverified")
        self.assertFalse(result.retryable)
        with patch("app.modules.episode_research_service.episode_research_enabled", return_value=True):
            self.assertTrue(review._should_research_episodes(payload, result))
        for season in (1, 2, 3):
            self.assertEqual(scraper.get_tv_season_detail("100", season), {})
            self.assertEqual(scraper.metadata_retry_after_seconds("100", "tv", season), 0)
        self.assertEqual(scraper.get_tv_season_detail("100", 4)["season_number"], 4)

    def test_sensitive_source_ancestor_and_episode_title_never_reach_model(self):
        secret = "sk-abcdefghijklmnop123456"
        for source in ("ancestor", "episode"):
            with self.subTest(source=source):
                scraper, client = self._scraper()
                payload = _review_payload()
                if source == "ancestor":
                    payload["directory"] = f"/动漫/测试动画.{secret}/Season 01"
                    payload["files"][0]["name"] = "S01E01.mkv"
                else:
                    detail = _season()
                    detail["episodes"][0]["name"] = secret
                    client.tv_season_detail.side_effect = None
                    client.tv_season_detail.return_value = detail
                model = _model()
                outcome = self._run(payload, scraper, model)
                self.assertFalse(outcome.approved)
                self.assertNotIn(secret, str(model.requests))

    def test_movie_evidence_includes_credits_runtime_and_aliases(self):
        detail = {"id": 100, "title": "测试电影", "original_title": "Test Film", "media_type": "movie",
                  "release_date": "2026-01-01", "runtime": 123,
                  "alternative_titles": {"titles": [{"title": "测试影片"}]}}
        scraper, _ = self._scraper(detail)
        payload = _review_payload()
        payload["files"][0].update(name="测试影片.2026.Directors.Cut.1080p.BluRay.mkv", season=None, episode=None)
        payload["directory"] = "/电影/测试影片"
        payload["candidates"][0].update(title="测试电影", media_type="movie")
        credited = {**detail, "credits": {"cast": [{"name": "演员甲", "character": "角色甲"}],
                                         "crew": [{"name": "导演乙", "job": "Director"}]}}
        model = _model()
        with patch.object(scraper, "get_detail_with_credits", return_value=credited):
            result = self._run(payload, scraper, model)
        self.assertTrue(result.approved)
        self.assertEqual(result.resolution["position"], "not_applicable")
        rendered = str(model.requests)
        for value in ("演员甲", "导演乙", "runtime", "123", "测试影片"):
            self.assertIn(value, rendered)

    def test_real_parser_reuses_confirmed_chapter_season_without_claiming_human_approval(self):
        title, chapter = "桃源暗鬼", "日光·華嚴瀑布篇"
        def filename(episode: int) -> str:
            return f"[ANi] {title}：{chapter} - {episode:02d} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
        detail = {"id": 100, "name": title, "original_name": title, "media_type": "tv",
                  "first_air_date": "2025-07-12", "seasons": [
                      {"season_number": 1, "name": "Season 1", "episode_count": 24},
                      {"season_number": 2, "name": "Season 2", "episode_count": 12},
                  ]}
        scraper, _ = self._scraper(detail)
        payload = _review_payload()
        payload["directory"] = "待整理"
        payload["files"][0].update(name=filename(9), season=None, episode=9)
        payload["candidates"][0].update(title=title, year="2025")
        before = source_candidate_evidence(scraper, payload, payload["candidates"][0], detail)
        self.assertEqual(before["position"], "unresolved")
        db.add_organize_log(
            "guangya", "待整理", "/动漫/桃源暗鬼/Season 02/S02E08.mp4", "history-8", "success", "100",
            provider="tmdb", external_id="100", operation_type="reorganize", original_name=filename(8),
            media_type="tv", title=title, year="2025", season=2, episode=8,
            release_parse={"manual_position": {"version": 1, "source": "manual_correction", "season": 2, "episode": 8}},
        )
        after = source_candidate_evidence(scraper, payload, payload["candidates"][0], detail)
        self.assertEqual(after["identity"], "verified")
        self.assertEqual(after["position_reasons"], [])
        self.assertEqual(after["files"][0]["source_position"], {"season": None, "episode": 9})
        self.assertEqual(after["files"][0]["effective_position"], {"season": 2, "episode": 9})
        self.assertFalse(after["files"][0]["manual_position"])

    def test_only_typed_transient_model_failures_authorize_retry(self):
        class FailingModel:
            def __init__(self, error):
                self.error = error

            async def stream(self, _request, *, cancellation):
                if self.error is not None:
                    raise self.error
                yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")

        for kind, http_status, retryable in (("read_timeout", None, True), ("http_error", 429, True),
                                           ("http_error", 503, True), ("http_error", 401, False),
                                           ("invalid_response", None, False)):
            with self.subTest(kind=kind, http_status=http_status):
                scraper, _ = self._scraper()
                error = ModelProviderError("模型自由文本不能授权 retry")
                error.failure = ProviderFailure(kind, "read", "responses", 1, http_status, False, 1, 30, 70)
                result = self._run(_review_payload(), scraper, FailingModel(error))
                self.assertEqual(result.retryable, retryable)
                self.assertEqual(result.status, "failed")
