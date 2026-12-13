"""TMDB 单季清单与 Agent 身份验收。数据全部来自内存。"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from app.agent.kernel.task_evidence import matches_read
from app.agent.kernel.task_state import task_projection
from app.clients.tmdb import TMDBClient
from app.discovery.models import ProviderInvalidResponse
from app.discovery.providers.tmdb import TMDBProvider
from tests.test_agent_task_scoped_acceptance import complete, create, observed

METHOD = "media.episodes"
ARGS = {"tmdb_id": "00123", "season": 0}
CHECKS = [{"path": "/source_complete", "equals": True}, {"path": "/episodes", "count": 4},
          {"path": "/episodes/0/episode_number", "equals": 7},
          {"path": "/episodes/3/episode_number", "equals": 19}]
IDENTITY = {"path": "/identity_complete", "equals": True}


def _rows() -> list[dict]:
    return [{"episode_number": n, "id": identity, "season_number": 0, "show_id": 123}
            for n, identity in ((7, 401), (14, 845), (8, 209), (19, 570))]


def _season(rows) -> dict:
    client = Mock(spec=TMDBClient)
    client.tv_season_detail.return_value = {"season_number": 0, "episodes": rows}
    result = TMDBProvider(client).get_episodes(**ARGS)
    client.tv_season_detail.assert_called_once_with("123", 0)
    return {"ok": True, "status": "success", **result}


def _contract(checks=CHECKS):
    return {"kind": "scoped_read", "method": METHOD, "arguments": ARGS, "expected": checks}


@pytest.mark.parametrize("change", [
    {"id": 845}, {"id": True}, {"id": -1}, {"id": 0}, {"id": "845"}, {"show_id": 321},
])
def test_provider_rejects_invalid_or_ambiguous_middle_row(change):
    rows = _rows()
    rows[2].update(change)
    with pytest.raises(ProviderInvalidResponse):
        _season(rows)


def test_empty_or_unidentified_specials_still_answer_inventory_but_cannot_prove_identities():
    empty = _season([])
    assert empty["source_complete"] and empty["total"] == 0 and not empty["identity_complete"]
    assert matches_read(_contract([{"path": "/episodes", "count": 0}]), METHOD, ARGS, empty)
    rows = _rows()
    del rows[1]["id"]
    rows[2]["id"] = None
    result = _season(rows)
    assert result["source_complete"] and not result["identity_complete"]
    assert [e["id"] for e in result["episodes"]] == [401, None, None, 570]
    assert matches_read(_contract(), METHOD, ARGS, result)
    assert not matches_read(_contract([IDENTITY]), METHOD, ARGS, result)
    assert not matches_read(_contract([IDENTITY]), METHOD, ARGS, {**result, "identity_complete": True})


def test_scoped_read_checks_all_ids_even_if_contract_only_probes_endpoints():
    result = _season(_rows())
    assert result["identity_complete"]
    assert [e["episode_number"] for e in result["episodes"]] == [7, 14, 8, 19]
    task = observed(create(_contract()), METHOD, ARGS, result)
    assert task_projection(task)["ready_read_evidence"]
    damaged = deepcopy(result)
    damaged["episodes"][2]["id"] = damaged["episodes"][1]["id"]
    refreshed = observed(task, METHOD, ARGS, damaged)
    assert not task_projection(refreshed)["ready_read_evidence"]
    with pytest.raises(ValueError, match="actual READ evidence"):
        complete(refreshed)
    repaired = complete(observed(refreshed, METHOD, ARGS, result))
    assert task_projection(repaired)["declared_checks_verified"] is True
    assert task_projection(repaired)["goal_verified"] is False


@pytest.mark.parametrize("change", [
    {"tmdb_id": "321"}, {"season_number": 1}, {"season_number": False}, {"total": 5},
    {"media_type": "movie"}, {"provider": "other"}, {"source_complete": False},
])
def test_task_requires_a_complete_result_from_the_requested_show_and_season(change):
    result = _season(_rows())
    assert matches_read(_contract([IDENTITY]), METHOD, ARGS, result)
    assert not matches_read(_contract([IDENTITY]), METHOD, ARGS, {**result, **change})


def test_episode_validation_does_not_change_other_scoped_reads():
    acceptance = {"kind": "scoped_read", "method": "library.episodes", "arguments": {},
                  "expected": [{"path": "/total", "equals": 2}]}
    assert matches_read(acceptance, "library.episodes", {}, {"ok": True, "total": 2})


def test_conflicting_season_does_not_reach_verified_complete_in_agent_session():
    from tools import agent_batch_sdk as bench

    catalog = json.loads(bench.DEFAULT_FIXTURE.read_text(encoding="utf-8"))["catalog"]
    case = asyncio.run(bench._run_case("sdk_identity_conflict", catalog))
    first, special = case["observations"]
    assert first["error"]["code"] == "invalid_response" and not first["ok"]
    assert special["result"]["identity_complete"] and special["effective"]
    assert case["turns"][-1]["verified"] == ["S00"]
    assert case["kernel_outcomes"] == {"blocked": 1}
