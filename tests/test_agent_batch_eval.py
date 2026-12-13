"""基准验收关注样本分母、逐项退化和隔离性，不锁死识别缺陷或当前命中数。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

import pytest

from tools import agent_batch_eval as bench
from tools.agent_batch_mapping import _score_positions
from tools.agent_batch_recognition import _decision


def sample(case_id, expected):
    return {"case_id": case_id, "filename": case_id + ".mkv", "parent_path": "/test",
            "batch_id": case_id.split("-")[0], "expected": expected, "tags": ["sample"]}


def observed(gold, *predictions):
    return [{**case, "actual": actual, "evidence": {}} for case, actual in zip(gold, predictions, strict=True)]


def test_score_requires_exact_identity_type_position_and_complete_batch():
    tv = _decision("10", "tv", 0, 1)
    film = _decision("10", "movie")
    wrong = _decision("10", "tv", 1, 1)
    stop = _decision()
    gold = [sample("a-1", tv), sample("a-2", tv), sample("b-1", film),
            sample("c-1", stop), sample("d-1", stop), sample("e-1", tv)]
    predictions = observed(gold, tv, wrong, film, stop, film, stop)
    result = bench.score_recognition(gold, predictions[::-1])
    summary = result["summary"]
    assert [c["outcome"] for c in result["cases"]] == [
        "exact", "wrong_accept", "exact", "correct_abstain", "unsafe_accept", "miss"]
    assert summary["exact"] == 2 and summary["resolvable"] == 4
    assert summary["accepted"] == 4 and summary["incorrect_accepts"] == 2
    assert summary["decision_accuracy"] == summary["precision"] == summary["abstention_recall"] == 0.5
    assert summary["correct_batches"] == 2 and summary["fully_automatic_batches"] == 1
    assert summary["abstained"] == summary["batches_with_abstentions"] == 2
    assert result["by_batch"]["c"]["exact_rate"] is None
    assert result["by_batch"]["e"]["precision"] is None
    assert result["by_tag"]["sample"]["files"] == len(gold)
    only_required_stop = bench.score_recognition([gold[3]], [predictions[3]])["summary"]
    assert only_required_stop["macro_exact_rate"] is None
    assert only_required_stop["decision_accuracy"] == 1 and only_required_stop["precision"] is None


def test_no_silent_drop_duplicate_or_forged_label():
    gold = [sample("x", _decision("10", "tv", 0, 1))]
    row, = observed(gold, _decision("10", "movie"))
    # 输出中自行携带的标注不参与计分。
    row["expected"] = row["actual"]
    assert bench.score_recognition(gold, [row])["summary"]["incorrect_accepts"] == 1
    for bad in ([], [row, row], [{**row, "case_id": "unknown"}], [{**row, "filename": "other.mkv"}],
                [{**row, "actual": _decision("10", "tv", False, 1)}],
                [{**row, "actual": _decision("10", "movie", 0, 1)}], [{**row, "actual": {}}]):
        with pytest.raises(ValueError):
            bench.score_recognition(gold, bad)


def test_mapping_validates_middle_id_indexes_and_types():
    gold = [[i, 1, 10+i, 0, i+1, 1010+i] for i in range(3)]
    mappings = [{"file_index": i, "source_season": 1, "source_episode": 10+i, "target_season": 0,
                 "target_episode": i+1, "episode_id": 1010+i} for i in range(3)]
    assert _score_positions(mappings[::-1], gold) == []
    preview = [{k: v for k, v in row.items() if k != "episode_id"} for row in mappings]
    assert _score_positions(preview, gold, preview_only=True) == []
    with pytest.raises(ValueError):
        _score_positions(preview, gold)
    mappings[1]["episode_id"] += 1000
    assert _score_positions(mappings, gold) == [1]
    assert _score_positions(mappings[:-1], gold) == [1, 2]
    with pytest.raises(ValueError):
        _score_positions([*mappings, mappings[0]], gold)
    with pytest.raises(ValueError):
        _score_positions([{**mappings[0], "target_season": False}], gold)


def test_worker_detects_swallowed_network_failure(monkeypatch):
    def fake_suite():
        try:
            socket.getaddrinfo("offline.invalid", 80)
        except RuntimeError:
            pass
        return {}

    monkeypatch.setattr(bench, "_run_suite", fake_suite)
    with pytest.raises(RuntimeError, match="网络访问尝试"):
        bench._offline_worker()


def test_worker_uses_private_temp_directory_without_inheriting_deployment(tmp_path, monkeypatch):
    # 只替换工作进程入口，仍以实际传递给子进程的环境启动 Python。
    launch = subprocess.run

    def inspect_worker(_command, **options):
        return launch([sys.executable, "-B", "-c",
                       "import json, os, tempfile; print(json.dumps(dict(tmp=tempfile.gettempdir(), "
                       "data=os.getenv('MEDIAFLUX_DATA_DIR'))))"], **options)

    monkeypatch.setenv("MEDIAFLUX_DATA_DIR", "production")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", inspect_worker)
    assert bench.evaluate_batch() == {"tmp": str(tmp_path), "data": None}


@pytest.fixture(scope="module")
def report():
    return bench.evaluate_batch()


def test_cli_repeats_in_private_runtime_with_separate_task_denominators(tmp_path, report):
    command = [sys.executable, str(Path(__file__).resolve().parents[1] / "tools/eval_agent.py"),
               "--batch-review", "--json"]
    completed = subprocess.run(command, cwd=tmp_path,
                               env={"MEDIAFLUX_DATA_DIR": str(tmp_path), "MEDIAFLUX_CONFIG_DIR": str(tmp_path),
                                    "MEDIAFLUX_STRM_DIR": str(tmp_path), "PYTHONIOENCODING": "utf-8",
                                    "TMPDIR": tempfile.gettempdir()},
                               check=True, capture_output=True, timeout=120)
    assert not list(tmp_path.iterdir())
    assert json.loads(completed.stdout) == report
    assert report["scope"] == "offline_synthetic_scripted" and report["ok"], report["failed_checks"]
    assert report["interaction"]["real_user_actions"] is None
    assert report["interaction"]["scripted_actions"] == {"clarification_reply": 1, "confirm": 2, "revoke": 1}
    assert report["interaction"]["clarification_requests"] == report["interaction"]["injected_approval_requests"] == 2
    assert report["interaction"]["approval_requests"] == 4
    assert report["mapping"]["summary"]["correct"] == report["mapping"]["summary"]["mappable"] == 83
    long, sparse, ambiguous = report["mapping"]["cases"]
    assert long["evidence"]["next_index"] == 80 and long["task_complete"]
    assert long["checks"]["changed_snapshot_blocked"] and long["checks"]["last_id_change_blocked"]
    assert sparse["task_complete"] and not ambiguous["task_complete"]
    assert ambiguous["checks"]["ambiguous_title_blocked"]
    assert report["recovery"]["summary"]["completed_tasks"] == 2
    sdk = report["sdk"]["summary"]
    assert sdk["cases"] == 5 and sdk["completed_tasks"] == 2
    assert sdk["effective_rate"] == 0.7 and sdk["effective_per_attempt"] == round(7/11, 6)


def test_per_case_regression_even_with_flat_aggregate(report):
    base = deepcopy(report)
    assert not bench.compare_batch(report, base)["regressions"]
    old, new = base["recognition"]["cases"], deepcopy(report)
    before, after = new["recognition"]["cases"][:2]
    old[0]["outcome"], old[1]["outcome"] = "exact", "miss"
    before["outcome"], after["outcome"] = "miss", "exact"
    new["sdk"]["cases"][0]["metrics"]["repeated_read_executions"] += 1
    new["sdk"]["cases"][0]["task_complete"] = False
    new["recovery"]["cases"][0]["interventions"].append("extra")
    changes = bench.compare_batch(new, base)
    assert changes["regressions"] == [f"recognition/{before['case_id']}", "sdk/sdk_repeated/completion",
                                      "sdk/sdk_repeated/repeated_read_executions", "recovery/expired_card/interventions"]
    assert len(changes["recognition_changes"]) == 2
    with pytest.raises(ValueError, match="不一致"):
        bench.compare_batch(report, {**base, "suite_sha256": "different"})
    base["recognition"]["cases"].pop()
    with pytest.raises(ValueError, match="缺项"):
        bench.compare_batch(report, base)


def test_batch_cli_flags_are_independent(monkeypatch, capsys, report, tmp_path):
    monkeypatch.setattr(bench, "evaluate_batch", lambda: {**deepcopy(report), "no_incorrect_accepts": False})
    from tools.eval_agent import main

    assert main(["--batch-review", "--batch-strict", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["failed_checks"] == ["recognition/incorrect_accepts"]
    base = tmp_path / "base.json"
    base.write_text(json.dumps(report), encoding="utf-8")
    assert main(["--batch-review", "--batch-baseline", str(base), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["comparison"]["regressions"] == []
    with pytest.raises(SystemExit):
        main(["--batch-review", "--matrix"])
