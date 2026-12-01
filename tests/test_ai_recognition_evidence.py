"""AI 回退读到实际失败证据，并能明确保留未知而不制造新候选。"""
from __future__ import annotations

import json
import unittest
from typing import cast
from unittest.mock import Mock, patch

from app.clients.ai_recognition import (
    AIRecognitionCandidate, AIRecognitionClient, AIRecognitionError,
    AIRecognitionInput, AIRecognitionResult, _parse_result,
)
from app.clients.tmdb import TMDBClient
from app.modules.scraper import Candidate, CandidateScoreBreakdown, RecognitionResult, TMDBScraper
from tests.support import IsolatedDatabaseTestCase
from tests.test_ai_recognition import _Response, _Session, _TMDBClient, _choice


def _uncertain_payload() -> dict:
    return {
        "decision": "needs_evidence", "missing_evidence": ["release_year", "work_identity"],
        "title": "", "original_title": "", "year": None, "media_type": "movie",
        "season": None, "episode": None, "aliases": [], "confidence": 0.0,
    }


class RecognitionEvidenceContractTests(unittest.TestCase):
    def test_provider_receives_failure_context_and_bounded_real_candidates(self):
        session = _Session(_Response(_choice(json.dumps(_uncertain_payload()))))
        client = AIRecognitionClient(
            api_url="https://ai.invalid/v1/chat/completions", model="test-model", session=session,
        )
        candidates = tuple(AIRecognitionCandidate(
            title=f"Same Title {index}", year="2024", media_type="movie",
            aliases=tuple(f"alias{number}" for number in range(9)),
            rejected_constraints=("year_missing",),
        ) for index in range(5))
        result = client.recognize(AIRecognitionInput(
            normalized_title="Same Title", source_name="/private/collection/Same.Title.DC.mkv",
            failure_reasons=("ambiguous_title",), candidates=candidates,
        ))
        request = session.calls[0][1]["json"]
        evidence = json.loads(request["messages"][-1]["content"])
        self.assertEqual(evidence["source_name"], "Same.Title.DC.mkv")
        self.assertNotIn("/private/", json.dumps(evidence))
        self.assertEqual(evidence["failure_reasons"], ["ambiguous_title"])
        self.assertEqual(len(evidence["candidates"]), 3)
        self.assertEqual(len(evidence["candidates"][0]["aliases"]), 5)
        self.assertEqual(result.decision, "needs_evidence")
        self.assertEqual(result.missing_evidence, ("release_year", "work_identity"))

    def test_candidate_credentials_are_blocked_before_provider_request(self):
        session = _Session()
        client = AIRecognitionClient(
            api_url="https://ai.invalid/v1/chat/completions", model="test-model", session=session,
        )
        with self.assertRaises(AIRecognitionError):
            client.recognize(AIRecognitionInput(
                normalized_title="Movie", candidates=(AIRecognitionCandidate(
                    title="Movie", aliases=("https://user:password@example.invalid/private",),
                ),),
            ))
        self.assertEqual(session.calls, [])

    def test_uncertainty_must_name_a_valid_missing_fact(self):
        for changes in (
            {"missing_evidence": []}, {"missing_evidence": ["invented"]},
            {"missing_evidence": ["release_year", "release_year"]},
            {"missing_evidence": [{}]}, {"decision": "normalize"},
        ):
            with self.subTest(changes=changes), self.assertRaises(AIRecognitionError):
                _parse_result({**_uncertain_payload(), **changes})

    def test_normalized_suggestion_requires_a_title_and_no_open_evidence(self):
        raw = {**_uncertain_payload(), "decision": "normalize", "missing_evidence": []}
        with self.assertRaises(AIRecognitionError):
            _parse_result(raw)
        result = _parse_result({**raw, "title": "A Movie"})
        self.assertEqual(result.title, "A Movie")
        self.assertEqual(result.decision, "normalize")


class RecognitionEvidencePipelineTests(IsolatedDatabaseTestCase):
    def test_uncertainty_keeps_candidates_and_does_not_run_speculative_tmdb_search(self):
        scraper = TMDBScraper(client=cast(TMDBClient, _TMDBClient()))
        self.addCleanup(scraper.close)
        candidate = Candidate(
            tmdb_id="42", title="Original Movie", year="2024", media_type="movie", score=0.6,
            original_title="Original", aliases=["Alias"],
            score_breakdown=CandidateScoreBreakdown(rejected_constraints=["year_missing"]),
        )
        failed = RecognitionResult(
            status="low_confidence", need_confirm=True, candidates=[candidate],
            rejected_constraints=["ambiguous_title"], error="版本不明确",
        )
        provider = Mock()
        provider.recognize.return_value = AIRecognitionResult(
            title="", original_title="", year=None, media_type="movie", season=None,
            episode=None, aliases=(), confidence=0.0,
            decision="needs_evidence", missing_evidence=("edition", "work_identity"),
        )
        with patch("app.modules.scraper.get_bool", return_value=True), patch(
            "app.modules.scraper.is_agent_llm_enabled", return_value=True,
        ), patch.object(scraper, "_ai_provider_settings", return_value=(
            "https://ai.invalid/v1/chat/completions", "model", "", 10, "chat_completions",
        )), patch("app.modules.scraper.AIRecognitionClient", return_value=provider), patch.object(
            scraper, "search",
        ) as search:
            first = scraper._ai_fallback("Original.Movie.DC.mkv", "", failed)
            second = scraper._ai_fallback("Original.Movie.DC.mkv", "", failed)
        self.assertIs(first, failed)
        self.assertIs(second, failed)
        self.assertEqual(first.candidates, [candidate])
        self.assertTrue(first.need_confirm)
        self.assertEqual(first.error, "版本不明确")
        self.assertEqual(first.ai_diagnostic["reason"], "needs_evidence")
        self.assertEqual(first.ai_diagnostic["missing_evidence"], ["edition", "work_identity"])
        self.assertEqual(provider.recognize.call_count, 1)
        provided = provider.recognize.call_args.args[0].safe_payload()
        self.assertIn("ambiguous_title", provided["failure_reasons"])
        self.assertEqual(provided["candidates"][0]["rejected_constraints"], ["year_missing"])
        search.assert_not_called()

    def test_batch_review_identity_cache_has_reader_lifetime(self):
        scraper = TMDBScraper(client=cast(TMDBClient, _TMDBClient()))
        scraper.recognition_review_identity_cache["evidence-hash"] = {"tmdb_id": "42"}
        self.assertTrue(scraper.close())
        self.assertEqual(scraper.recognition_review_identity_cache, {})
