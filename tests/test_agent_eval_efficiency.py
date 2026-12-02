"""离线验收器的效率计数不能以外层工具或缺失轨迹充数。"""

from copy import deepcopy

from tools import eval_agent
from tests import test_agent_live_eval as live_fixtures

cases = live_fixtures.cases
native_actor = live_fixtures.native_actor


def test_evaluation_counts_verified_host_sdk_attempts_not_run_code_calls(native_actor):
    case, row, host = native_actor
    repeated = {**deepcopy(host["sdk_reads"][0]), "evidence_id": "second-read", "source": "host-raw.jsonl#second-read"}
    host["sdk_reads"].append(repeated)
    row["tools"] = [{"tool": "agent.run_code", "public": {"ok": True}} for _ in range(8)]
    result = eval_agent.assess_live_task(case, row, host_evidence=host)
    assert result["sdk_reads"] == {"available": True, "attempts": 2, "distinct_queries": 1,
                                   "repeated_queries": 1, "binding_failures": 0, "comparison_complete": True}
    assert result["execution_mode"] == "deterministic"
    summary = eval_agent.summarize_live_tasks([case], [row], host_evidence=[host])
    assert summary["summary"]["sdk_reads"]["coverage_complete"] is True
    assert summary["summary"]["sdk_reads"]["attempts"] == 2
    # 原验收结果不因重复计数发生变化；不以单个fixture报告生产效率提升。
    assert "周星驰" not in str(result["sdk_reads"])


def test_missing_or_mismatched_host_observations_are_unknown_not_zero(native_actor):
    case, row, host = native_actor
    for evidence in (None, {**host, "run_id": "another-run"}):
        result = eval_agent.assess_live_task(case, row, host_evidence=evidence)
        assert result["sdk_reads"]["available"] is False
        assert result["sdk_reads"]["attempts"] is None
    summary = eval_agent.summarize_live_tasks([case], [row])
    assert summary["summary"]["sdk_reads"]["coverage_complete"] is False
    assert summary["summary"]["sdk_reads"]["cases_with_observations"] == 0


def test_sdk_query_comparison_is_normalized_and_keeps_scope_changes_separate():
    rows = [
        {"method": "cloud.list", "arguments": {"parent_id": "A", "recursive": True}},
        {"method": "cloud.list", "arguments": {"recursive": True, "parent_id": "A"}},
        {"method": "cloud.list", "arguments": {"parent_id": "B", "recursive": True}},
        {"method": "cloud.search_files", "arguments": {"parent_id": "A", "recursive": True}, "phase": "binding"},
    ]
    assert eval_agent._sdk_efficiency(rows) == {
        "available": True, "attempts": 4, "distinct_queries": 3,
        "repeated_queries": 1, "binding_failures": 1, "comparison_complete": True,
    }
