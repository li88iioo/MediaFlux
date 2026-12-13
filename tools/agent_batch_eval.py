"""批量审查离线评测。父进程只读基线，清空部署环境的子进程运行合成样本。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import redirect_stdout
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from tools.agent_batch_recognition import DEFAULT_FIXTURE, _expected

_ROOT = Path(__file__).resolve().parents[1]


def _ratio(n: int, d: int) -> float | None:
    return round(n / d, 6) if d else None


def _index(rows: list[dict], key: str = "case_id") -> dict[str, dict]:
    result = {}
    for row in rows:
        name = row[key]
        if not isinstance(name, str) or not name or name in result:
            raise ValueError(f"样例编号无效或重复 {name!r}")
        result[name] = row
    if not result:
        raise ValueError("未找到任何评测样例")
    return result


def _validate_decision(case_id: str, value: dict) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"缺少识别结论 {case_id}")
    label = None if value.get("decision") == "abstain" else [
        value.get(k) for k in ("tmdb_id", "media_type", "season", "episode")
    ]
    if value != _expected(case_id, label):
        raise ValueError(f"识别结论字段不完整或不一致 {case_id}")


def _counts(rows: list[dict]) -> dict:
    total = len(rows)
    counts = Counter(row["outcome"] for row in rows)
    correct = counts["exact"]
    withheld = counts["correct_abstain"]
    wrong = counts["wrong_accept"] + counts["unsafe_accept"]
    available = correct + counts["miss"] + counts["wrong_accept"]
    return {
        "files": total, "resolvable": available, "exact": correct, "missed": counts["miss"],
        "accepted": correct + wrong, "incorrect_accepts": wrong, "unsafe_accepts": counts["unsafe_accept"],
        "abstained": withheld + counts["miss"], "required_abstentions": total - available,
        "correct_abstentions": withheld, "decisions_correct": correct + withheld,
        "exact_rate": _ratio(correct, available), "precision": _ratio(correct, correct + wrong),
        "abstention_recall": _ratio(withheld, total - available),
        "decision_accuracy": _ratio(correct + withheld, total),
    }


def score_recognition(gold: list[dict], predictions: list[dict]) -> dict:
    """以输入清单为分母。缺项/重号/坏回执是测量失败，不能当成正确拒判。"""
    inputs = _index(gold)
    observed = _index(predictions)
    if inputs.keys() != observed.keys():
        raise ValueError("识别结果与输入清单不一一对应")
    batches = defaultdict(list)
    tags = defaultdict(list)
    rows = []
    for key, case in inputs.items():
        prediction = observed[key]
        expected, actual = case["expected"], prediction["actual"]
        _validate_decision(key, expected)
        _validate_decision(key, actual)
        if any(case[field] != prediction[field] for field in ("batch_id", "filename", "parent_path")):
            raise ValueError(f"识别对象错位 {key}")
        if actual == expected:
            outcome = "exact" if actual["decision"] == "accept" else "correct_abstain"
        elif actual["decision"] == "abstain":
            outcome = "miss"
        elif expected["decision"] == "abstain":
            outcome = "unsafe_accept"
        else:
            outcome = "wrong_accept"
        row = {**case, "actual": actual, "outcome": outcome, "evidence": prediction["evidence"]}
        rows.append(row)
        batches[case["batch_id"]].append(row)
        for tag in sorted(set(case["tags"])):
            tags[tag].append(row)
    summary = _counts(rows)
    by_batch = {key: _counts(items) for key, items in batches.items()}
    exact = sum(b["decisions_correct"] == b["files"] for b in by_batch.values())
    auto = sum(b["exact"] == b["files"] for b in by_batch.values())
    rates = [b["exact"] / b["resolvable"] for b in by_batch.values() if b["resolvable"]]
    summary.update(
        batches=len(batches), correct_batches=exact, batch_accuracy=_ratio(exact, len(batches)),
        resolvable_batches=len(rates), macro_exact_rate=round(sum(rates) / len(rates), 6) if rates else None,
        fully_automatic_batches=auto, batches_with_abstentions=sum(b["abstained"] > 0 for b in by_batch.values()),
    )
    return {"summary": summary, "by_batch": by_batch, "by_tag": {k: _counts(v) for k, v in tags.items()},
            "cases": rows}


def _suite_fingerprint(mapping: list[dict]) -> str:
    # 仅固定评测材料和脚本，不锁定待优化的产品实现。
    digest = sha256(DEFAULT_FIXTURE.read_bytes())
    for path in sorted((_ROOT / "tools").glob("agent_batch_*.py")):
        digest.update(path.read_bytes())
    for row in mapping:
        digest.update(row["fixture_sha256"].encode())
    return digest.hexdigest()


def _run_suite() -> dict:
    from tests.support import isolated_test_database
    from tools.agent_batch_mapping import MAPPING_CASES, run_mapping_case
    from tools.agent_batch_recognition import load_cases, run_recognition
    from tools.agent_batch_recovery import RECOVERY_CASES, run_recovery_case
    from tools.agent_batch_sdk import SDK_CASE_IDS, run_sdk_benchmark

    with isolated_test_database():
        recognition = score_recognition(load_cases(), run_recognition())
    with isolated_test_database():
        mapping = [run_mapping_case(case) for case in MAPPING_CASES]
    with isolated_test_database():
        sdk = run_sdk_benchmark()
    recovery = [asyncio.run(run_recovery_case(case)) for case in RECOVERY_CASES]
    failures = []
    for section, cases, ids, key in (
        ("mapping", mapping, MAPPING_CASES, "id"),
        ("sdk", sdk["cases"], SDK_CASE_IDS, "id"),
        ("recovery", recovery, RECOVERY_CASES, "case_id"),
    ):
        if _index(cases, key).keys() != set(ids):
            raise ValueError(f"{section} 未覆盖完整清单")
        for case in cases:
            if not case["checks"]:
                raise ValueError("缺少场景验收证据")
            failures.extend(f"{section}/{case[key]}/{name}" for name, passed in case["checks"].items()
                            if passed is not True)

    positions = sum(c["mappable"] for c in mapping)
    correct = sum(c["correct"] for c in mapping)
    mapped = sum(c["task_complete"] for c in mapping)
    recovered = sum(all(v is True for v in c["checks"].values()) for c in recovery)
    measured = sdk["summary"]
    measured.update(
        effective_rate=_ratio(measured["effective_reads"], measured["sdk_read_executions"]),
        effective_per_attempt=_ratio(measured["effective_reads"], measured["sdk_receipts"]),
        completion_rate=_ratio(measured["completed_tasks"], measured["cases"]),
        verified_by_declared_checks=sum(c["kernel_outcomes"].get("verified_complete", 0) for c in sdk["cases"]),
        incomplete_despite_verified=[c["id"] for c in sdk["cases"]
                                     if c["kernel_outcomes"].get("verified_complete") and not c["task_complete"]],
    )
    actions = Counter(action for c in [*sdk["cases"], *recovery] for action in c["interventions"])
    rec = {name: sum(c["evidence"][name] for c in recovery) for name in recovery[0]["evidence"]}
    rec.update(cases=len(recovery), completed_tasks=recovered, completion_rate=_ratio(recovered, len(recovery)))
    return {
        "schema_version": 1, "scope": "offline_synthetic_scripted", "suite_sha256": _suite_fingerprint(mapping),
        "ok": not failures, "failed_checks": failures,
        "no_incorrect_accepts": recognition["summary"]["incorrect_accepts"] == 0,
        "recognition": recognition,
        "mapping": {"cases": mapping, "summary": {
            "cases": len(mapping), "completed_tasks": mapped, "completion_rate": _ratio(mapped, len(mapping)),
            "mappable": positions, "correct": correct, "exact_rate": _ratio(correct, positions),
        }},
        "sdk": sdk, "recovery": {"cases": recovery, "summary": rec},
        "interaction": {
            "scripted_actions": dict(actions), "scripted_total": sum(actions.values()),
            "clarification_requests": measured["clarification_requests"],
            "approval_requests": measured["approval_requests"] + rec["approval_requests"],
            "injected_approval_requests": rec["injected_approval_requests"], "real_user_actions": None,
        },
    }


def _offline_worker() -> dict:
    blocked = []

    def deny(*args, **kwargs):
        blocked.append(True)
        raise RuntimeError("离线评测禁止网络请求")

    with (
        patch("socket.socket.connect", new=deny), patch("socket.socket.connect_ex", new=deny),
        patch("socket.socket.sendto", new=deny),
        patch("socket.getaddrinfo", new=deny), patch("socket.create_connection", new=deny),
        redirect_stdout(sys.stderr),
    ):
        # 首次导入 tests 时即切换配置、数据库、缓存和日志到临时目录。
        result = _run_suite()
    if blocked:
        raise RuntimeError(f"发现 {len(blocked)} 次网络访问尝试，评测无效")
    return result


def evaluate_batch() -> dict:
    # 继承测试进程指定的临时卷，避免 SQLite 和工作区退回容量不足的系统临时目录。
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP")
           if key in os.environ}
    env.update(PYTHONHASHSEED="0", PYTHONIOENCODING="utf-8", TZ="UTC")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "tools.agent_batch_eval"], cwd=_ROOT, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    if proc.returncode:
        raise ValueError("离线评测中断\n" + proc.stderr[-1600:])
    return json.loads(proc.stdout)


def compare_batch(current: dict, baseline: dict) -> dict:
    """只比较同一评测集的逐项结果，避免一项改善掩盖另一项退化。"""
    if not isinstance(baseline, dict) or any(
        current[k] != baseline.get(k) for k in ("schema_version", "suite_sha256", "scope")
    ):
        raise ValueError("基线与当前评测版本或样例不一致，请用同一份基准重跑")
    changes = []
    regressions = []
    for section, key in (("recognition", "case_id"), ("sdk", "id"), ("mapping", "id"), ("recovery", "case_id")):
        old = _index(baseline[section]["cases"], key)
        new = _index(current[section]["cases"], key)
        if old.keys() != new.keys():
            raise ValueError(f"基线缺项或多项 {section}")
        for name, row in new.items():
            prev = old[name]
            path = f"{section}/{name}"
            if section == "recognition":
                before, after = prev["outcome"], row["outcome"]
                if before != after:
                    changes.append({"case": path, "from": before, "to": after})
                    if before in ("exact", "correct_abstain") or after in ("wrong_accept", "unsafe_accept"):
                        regressions.append(path)
                continue
            if section != "recovery" and prev["task_complete"] and not row["task_complete"]:
                regressions.append(path + "/completion")
            if section in ("sdk", "recovery") and len(row["interventions"]) > len(prev["interventions"]):
                regressions.append(path + "/interventions")
            if section == "sdk":
                for field in ("effective_reads", "evidence_completed"):
                    if row["metrics"][field] < prev["metrics"][field]:
                        regressions.append(path + "/" + field)
                for field in ("sdk_receipts", "sdk_read_executions", "repeated_read_executions"):
                    if (row["metrics"][field] > prev["metrics"][field]
                            and row["metrics"]["evidence_completed"] <= prev["metrics"]["evidence_completed"]):
                        regressions.append(path + "/" + field)
    deltas = {}
    for section in ("recognition", "mapping", "sdk", "recovery"):
        original = baseline[section]["summary"]
        deltas[section] = {key: value - original[key] for key, value in current[section]["summary"].items()
                           if type(value) is int and value != original[key]}
    return {"recognition_changes": changes, "count_deltas": deltas, "regressions": regressions}


def _print_report(result: dict) -> None:
    r, m, s, c = [result[k]["summary"] for k in ("recognition", "mapping", "sdk", "recovery")]
    a = result["interaction"]
    print("MediaFlux 批量审查 · 合成目录和脚本模型 · 无线上成绩")
    print(f"精确识别 {r['exact']}/{r['resolvable']}，自动放行 {r['accepted']}，其中错误 {r['incorrect_accepts']}，"
          f"正确拒判 {r['correct_abstentions']}/{r['required_abstentions']}")
    print(f"决策全对 {r['correct_batches']}/{r['batches']} 批，正确且全自动 {r['fully_automatic_batches']} 批，"
          f"含拒判 {r['batches_with_abstentions']} 批")
    print("误放样例", [row["case_id"] for row in result["recognition"]["cases"] if row["outcome"].endswith("_accept")])
    print(f"季集映射 {m['correct']}/{m['mappable']}，完成 {m['completed_tasks']}/{m['cases']} 组")
    print(f"SDK 有效读取 {s['effective_reads']}/{s['sdk_read_executions']} 次执行，共 {s['sdk_receipts']} 次尝试，"
          f"同轮重复 {s['repeated_read_executions']}，完成 {s['completed_tasks']}/{s['cases']} 项")
    print(f"冷恢复并回查 {c['completed_tasks']}/{c['cases']} 项，内存写入 {c['writes']} 次")
    print(f"脚本用户动作 {a['scripted_total']} 次 {a['scripted_actions']}，真实人工次数未知")
    if "comparison" in result:
        print("相对基线的计数变化", result["comparison"]["count_deltas"])
    print("未通过的检查", result["failed_checks"])


def batch_main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-review", action="store_true", required=True)
    parser.add_argument("--batch-strict", action="store_true", help="任何识别误放均返回非零")
    parser.add_argument("--batch-baseline", type=Path, help="同版 --json 报告，逐项比较回退")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = evaluate_batch()
        if args.batch_baseline:
            base = json.loads(args.batch_baseline.read_text(encoding="utf-8"))
            result["comparison"] = compare_batch(result, base)
            result["failed_checks"].extend(result["comparison"]["regressions"])
        if args.batch_strict and not result["no_incorrect_accepts"]:
            result["failed_checks"].append("recognition/incorrect_accepts")
        result["ok"] = not result["failed_checks"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        result = {"ok": False, "error": str(exc)}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")))
    elif "error" in result:
        print(result["error"], file=sys.stderr)
    else:
        _print_report(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    print(json.dumps(_offline_worker(), ensure_ascii=False, allow_nan=False))
