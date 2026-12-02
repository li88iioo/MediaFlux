"""运行实际前端状态投影；无需浏览器，不把读取回执展示成业务核验。"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.test_agent_kernel_metrics import COMPLETE_TASK


def test_frontend_task_verification_requires_host_scope_and_boolean_proof():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable; browser suite also covers this rendering")
    source = (Path(__file__).resolve().parents[1] / "app/static/js/agent.js").read_text()
    functions = source.split("    function classifyPublicTask(", 1)[1].split("    function clearTaskSnapshot(", 1)[0]
    program = "function classifyPublicTask(" + functions + """
        let input = '';
        for await (const chunk of process.stdin) input += chunk;
        const result = JSON.parse(input).map(task => {
            const status = classifyPublicTask(task);
            return {status, ...taskVerificationView(task, status)};
        });
        process.stdout.write(JSON.stringify(result));
    """
    tasks = [COMPLETE_TASK,
             {**COMPLETE_TASK, "goal_verified": True},
             {**COMPLETE_TASK, "verification_scope": "scoped_contracts", "goal_verified": "true"},
             {**COMPLETE_TASK, "verification_scope": "scoped_contracts", "goal_verified": True},
             {**COMPLETE_TASK, "verification_scope": "receipt_only", "goal_verified": True},
             {**COMPLETE_TASK, "status": "partial", "verification_scope": "scoped_contracts", "goal_verified": True}]
    completed = subprocess.run([node, "--input-type=module", "-e", program], input=json.dumps(tasks),
                               text=True, capture_output=True, check=True, timeout=15)
    results = json.loads(completed.stdout)
    assert [row["scope"] for row in results] == [
        "receipt_only", "receipt_only", "scoped_contracts", "verified", "receipt_only", "scoped_contracts",
    ]
    assert results[0]["completeLabel"] == "检查记录已齐备"
    assert "完整业务目标仍需核验" in results[0]["detail"]
    assert results[3]["completeLabel"] == "已核验约定结果"
    assert "未列入检查项" in results[3]["detail"]
    assert "尚未取得全部结果证明" in results[-1]["detail"]
