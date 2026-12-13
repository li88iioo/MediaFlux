"""恢复基准的正常路径和反例。只使用隔离 SQLite 和内存文件树。"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from app import database as db
from app.agent.kernel.ports import sdk_effects
from app.modules.agent_jobs_scheduler import AgentJobsScheduler
from tests import test_agent_effect_admission as admission
from tools.agent_batch_recovery import run_recovery_case


@pytest.mark.parametrize(("case_id", "actions"), [
    ("expired_card", ["confirm"]),
    ("revoked_card", ["confirm", "revoke"]),
])
def test_cold_read_has_separate_receipt_intervention_and_completion_evidence(case_id, actions):
    original_db, original_client = db.DB_PATH, sdk_effects.GuangYaClient
    report = asyncio.run(run_recovery_case(case_id))
    assert report == asyncio.run(run_recovery_case(case_id))
    assert db.DB_PATH == original_db and sdk_effects.GuangYaClient is original_client
    assert report["case_id"] == case_id and report["interventions"] == actions
    assert report["evidence"] == {
        "approval_requests": 2, "injected_approval_requests": 1,
        "jobs": 1, "writes": 1, "reads": 1, "model_calls": 4,
    }
    assert all(report["checks"].values()), report["checks"]
    stages = {event["stage"]: event for event in report["events"]}
    assert stages["write_receipt"]["status"] == "completed"
    assert stages["write_receipt"]["continuation"] == "pending" and stages["write_receipt"]["reads"] == 0
    assert stages["active_card"]["resumed"] == 0
    assert stages["cold_resume"]["reads"] == stages["cold_resume"]["writes"] == 1
    assert stages["injected_replay"]["error"] == "confirmation_invalid"
    assert ("revoke" in stages) == ("revoke" in actions)
    assert "mp4" not in json.dumps(report)


def test_worker_receipt_and_scheduler_return_value_alone_cannot_pass():
    # 模拟调度器领取后退出，保留真实写回执，但没有执行目标要求的回查。
    with patch.object(AgentJobsScheduler, "_run_due_continuation_once", side_effect=[0, 1, 0]):
        report = asyncio.run(run_recovery_case("revoked_card"))
    assert report["evidence"]["writes"] == 1 and report["evidence"]["reads"] == 0
    assert report["checks"]["receipt_leaves_read_pending"]
    assert not report["checks"]["readback_completed"]


def test_duplicate_provider_write_is_detected_even_with_one_completed_job():
    worker = admission._run_real_worker
    tree = admission._OfflineClient()

    def duplicate(row):
        manager = worker(row)
        tree.rename("rename", "admitted.mp4")
        return manager

    with patch.object(admission, "_OfflineClient", return_value=tree), patch.object(admission, "_run_real_worker", duplicate):
        report = asyncio.run(run_recovery_case("expired_card"))
    assert report["evidence"]["jobs"] == 1 and report["evidence"]["writes"] == 2
    assert report["checks"]["readback_completed"]
    assert not report["checks"]["no_duplicate_work"]
