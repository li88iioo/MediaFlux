"""基准要区分外层工具、SDK 执行、有效证据、声明条件和实际目标。"""

import asyncio
import json
import socket
import subprocess
from copy import deepcopy

import pytest

from tools import agent_batch_sdk as bench


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线 SDK 基准不得联网或启动子进程")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(subprocess, "Popen", deny)


@pytest.fixture
def report():
    return bench.run_sdk_benchmark()


def test_reproducible_and_read_only(report):
    assert report == bench.run_sdk_benchmark()
    assert tuple(case["id"] for case in report["cases"]) == bench.SDK_CASE_IDS
    assert all(all(case["checks"].values()) for case in report["cases"])
    assert report["summary"]["completed_tasks"] == sum(case["task_complete"] for case in report["cases"])
    assert report["summary"]["effective_reads"] == sum(
        row["effective"] for case in report["cases"] for row in case["observations"])
    output = json.dumps(report)
    for key in ("called_at", "completed_at", "response_path", "task_id", "turn_id", "request_id"):
        assert key not in output


def test_binding_error_does_not_count_as_execution_and_duplicate_only_earns_once(report):
    case = next(c for c in report["cases"] if c["id"] == "sdk_repeated")
    metrics = case["metrics"]
    assert metrics["tool_calls"] == 1
    assert metrics["sdk_receipts"] == case["sdk_attempts"]["attempts"] == 4
    assert metrics["sdk_read_executions"] == metrics["successful_reads"] == 3
    assert metrics["failed_reads"] == 0
    assert metrics["binding_failures"] == metrics["repeated_read_executions"] == 1
    assert metrics["effective_reads"] == metrics["evidence_completed"] == 2
    invalid, regular, special, repeated = case["observations"]
    assert invalid["phase"] == "binding" and not invalid["execution_started"]
    assert regular["query_key"] == repeated["query_key"] != special["query_key"]
    assert regular["effective"] and repeated["matches_target"] and not repeated["effective"]


def test_provider_failure_and_semantically_wrong_success_are_both_incomplete(report):
    cases = {c["id"]: c for c in report["cases"]}
    missing = cases["sdk_source_failure"]
    assert missing["metrics"]["failed_reads"] == 1
    assert missing["observations"][-1]["error"]["code"] == "invalid_response"
    assert missing["turns"][-1]["task_status"] == "blocked"
    conflict = cases["sdk_identity_conflict"]
    assert conflict["metrics"]["sdk_read_executions"] == 2
    if conflict["kernel_outcomes"].get("verified_complete"):
        assert conflict["turns"][-1]["declared_checks_verified"]
    assert not conflict["observations"][0]["matches_target"]
    for case in (missing, conflict):
        assert case["metrics"]["evidence_completed"] == 1
        assert not case["task_complete"]


def test_question_is_not_a_user_action_and_reply_resumes_unfinished_season(report):
    cases = {c["id"]: c for c in report["cases"]}
    pending, resumed = cases["sdk_ask_only"], cases["sdk_ask_then_reply"]
    assert pending["metrics"]["clarification_requests"] == resumed["metrics"]["clarification_requests"] == 1
    assert not pending["interventions"] and not pending["task_complete"]
    assert resumed["interventions"] == ["clarification_reply"]
    assert [(r["turn"], r["arguments"]["season"]) for r in resumed["observations"]] == [(1, 1), (2, 0)]
    assert resumed["turns"][0]["verified"] == ["S01"]
    assert resumed["turns"][1]["revision"] > resumed["turns"][0]["revision"]
    assert resumed["kernel_outcomes"] == {"verified_complete": 1} and resumed["task_complete"]


def test_effectiveness_rejects_wrong_scope_or_incomplete_source(report):
    row = report["cases"][0]["observations"][1]
    assert bench._matches_target(row)
    for change in ({"partial": True}, {"source_complete": False}, {"tmdb_id": "1"}, {"season_number": True},
                   {"episodes": [None] * 48}, {"total": 47}):
        assert not bench._matches_target({**row, "result": {**row["result"], **change}})


def test_real_provider_response_change_alters_score(monkeypatch):
    catalog = json.loads(bench.DEFAULT_FIXTURE.read_text(encoding="utf-8"))["catalog"]
    frozen = bench.frozen_season

    def shifted(source, tmdb_id, season):
        data = deepcopy(frozen(source, tmdb_id, season))
        if season == 1:
            data["episodes"][18]["id"] += 10000
        return data

    monkeypatch.setattr(bench, "frozen_season", shifted)
    outcome = asyncio.run(bench._run_case("sdk_repeated", catalog))
    assert outcome["metrics"]["effective_reads"] == 1
    assert not outcome["task_complete"] and not all(outcome["checks"].values())
