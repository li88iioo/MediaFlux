"""固定样本覆盖与评测边界，不为当前版本的总分背书。"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app import database as db
from tests.support import isolated_test_database
from tools import agent_batch_recognition as bench


def _fixture():
    return json.loads(bench.DEFAULT_FIXTURE.read_text(encoding="utf-8"))


def _write_fixture(tmp_path, data):
    path = tmp_path / "input.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def observed():
    with (
        isolated_test_database(),
        patch("requests.Session.request", side_effect=AssertionError("network")) as http,
        patch("socket.getaddrinfo", side_effect=AssertionError("dns")) as dns,
        patch("socket.socket.connect", side_effect=AssertionError("network")) as connect,
    ):
        rows = bench.run_recognition()
        assert rows == bench.run_recognition()
        assert json.loads(json.dumps(rows, allow_nan=False)) == rows
        http.assert_not_called()
        dns.assert_not_called()
        connect.assert_not_called()
    return {row["case_id"]: row for row in rows}


def test_expected_manifest_is_independent_and_complete(observed):
    cases = bench.load_cases()
    assert len(cases) == len(observed) == 100
    assert len({row["batch_id"] for row in cases}) == 15
    assert {row["expected"]["decision"] for row in cases} == {"accept", "abstain"}
    assert cases == [{k: v for k, v in row.items() if k not in {"actual", "evidence"}}
                     for row in observed.values()]

    box = [row["expected"] for row in cases if row["batch_id"] == "kiva-box"]
    assert len(box) == 51
    assert [(row["season"], row["episode"]) for row in box if row["media_type"] == "tv"] == [
        *((1, n) for n in range(1, 49)), (0, 1), (0, 2),
    ]
    assert box[-1]["media_type"] == "movie" and box[-1]["tmdb_id"] != box[0]["tmdb_id"]
    for n in ("01", "13", "25", "37", "49", "50", "51"):
        source, short, clean = [observed[f"{prefix}-{n}"] for prefix in ("box", "short", "clean")]
        assert source["expected"] == short["expected"] == clean["expected"]
        assert source["filename"].removeprefix("[Neo·BiO] ") == short["filename"] == clean["filename"]
        assert source["parent_path"] == short["parent_path"] != clean["parent_path"]


def test_host_evidence_identifies_targets_and_conflicts(observed):
    guan = observed["guan-2"]
    assert "[20[GB]" in guan["filename"]
    assert guan["evidence"]["source_position"] == {"season": None, "episode": 20}
    assert guan["actual"] == guan["expected"]
    for case_id, reason in (
        ("absolute-3", "absolute_numbering_rolled_over_tmdb_seasons"),
        ("continuous-1", "continued_numbering_rebased_to_tmdb_season"),
    ):
        row = observed[case_id]
        assert row["evidence"]["source_position"]["episode"] == 13
        assert row["evidence"]["position_evidence"] == reason
        assert row["actual"]["season"] == 2 and row["actual"]["episode"] == 1
        assert row["evidence"]["coverage_verified"]

    for case_id, reason in (
        ("duplicate-1", "case_position_conflict"), ("duplicate-2", "case_position_conflict"),
        ("hole", "episode_boundary_unverified"), ("conflict", "source_tmdb_marker_conflict"),
    ):
        row = observed[case_id]
        assert row["evidence"]["status"] == "matched"
        assert row["actual"]["decision"] == "abstain" and row["actual"]["tmdb_id"] is None
        assert reason in row["evidence"]["reasons"]
        assert not row["evidence"]["coverage_verified"]
    assert observed["duplicate-1"]["evidence"]["group_size"] == 2
    assert observed["cinema-1"]["actual"]["tmdb_id"] != observed["cinema-2"]["actual"]["tmdb_id"]
    assert len(observed["tidal-3"]["evidence"]["candidate_ids"]) == 2
    assert observed["tidal-3"]["actual"]["decision"] == "abstain"


def test_annotations_cannot_select_candidates_or_override_provider_data(tmp_path):
    data = _fixture()
    data["batches"] = [batch for batch in data["batches"] if batch["batch_id"] == "guan"]
    data["gold"] = {key: data["gold"][key] for key in ("guan-1", "guan-2")}
    with isolated_test_database():
        before = bench.run_recognition(_write_fixture(tmp_path, data))
        data["gold"] = {"guan-1": None, "guan-2": ["990005", "movie", None, None]}
        after = bench.run_recognition(_write_fixture(tmp_path, data))
        for left, right in zip(before, after, strict=True):
            assert left["expected"] != right["expected"]
            assert left["actual"] == right["actual"] and left["evidence"] == right["evidence"]

        data["catalog"] = [entry for entry in data["catalog"] if entry["id"] != 990003]
        missing = bench.run_recognition(_write_fixture(tmp_path, data))
        assert all(row["actual"]["decision"] == "abstain" and not row["evidence"]["candidate_ids"]
                   for row in missing)


@pytest.mark.parametrize("change", ["duplicate", "unscored", "extra", "bool-season"])
def test_manifest_rejects_corrupt_denominators(tmp_path, change):
    data = _fixture()
    if change == "duplicate":
        data["batches"][0]["files"][1]["case_id"] = "box-01"
    elif change == "unscored":
        data["gold"].pop("box-01")
    elif change == "extra":
        data["gold"]["ghost"] = None
    else:
        data["gold"]["box-01"][2] = True
    with pytest.raises(ValueError):
        bench.load_cases(_write_fixture(tmp_path, data))


def test_rejects_unisolated_database_and_does_not_score_transport_failures():
    with patch.object(db, "_configured_test_mode", False), pytest.raises(RuntimeError, match="测试数据库"):
        bench.run_recognition()
    with isolated_test_database(), pytest.raises(RuntimeError, match="冻结"):
        with bench.frozen_scraper([]) as scraper:
            # 生产客户端通常会降级上游错误，基准必须显式报错。
            with pytest.raises(ValueError, match="路由"):
                scraper.client.get("/unsupported")
