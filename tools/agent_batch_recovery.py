"""离线恢复探针。仅在隔离的评测进程中串行运行，云盘是内存树。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import call, patch

RECOVERY_CASES = ("expired_card", "revoked_card")


def _verified_answer(conversation, reads: list[str]) -> bool:
    """匹配真实回查、工具回执和持久化答复，拒绝用写回执或脚本结尾替代。"""
    if len(conversation) < 2 or reads != ["admitted.mp4"]:
        return False
    tool, answer = conversation[-2:]
    if tool.get("role") != "tool" or tool.get("tool_name") != "guangya__inspect_after":
        return False
    result = json.loads(tool["content"])
    return (
        result.get("ok") is True and result.get("status") == "success"
        and result.get("data", {}).get("name") == reads[0]
        and answer.get("role") == "assistant" and reads[0] in answer.get("content", "")
        and "completion_receipt_id" not in answer
    )


async def run_recovery_case(case_id: str) -> dict[str, Any]:
    """跑真实 Web 会话、持久队列、签名票据和冷调度。输出不含运行 ID 或模型文本。"""
    if case_id not in RECOVERY_CASES:
        raise ValueError("未知恢复场景")

    # tests 在首次导入时设置临时安装目录，必须先于 app。复用离线依赖，不运行 pytest 用例。
    from tests import test_agent_effect_continuation as fixture
    from tests.support import isolated_test_database
    from tests.test_agent_effect_admission import _OfflineClient, _offline_runtime, _paused_manager, _run_real_worker
    from app import database as db
    from app.agent import effect_completion
    from app.agent.confirmation import SQLiteConfirmationStore
    from app.agent.feature_gate import initialize_runtime_fence
    from app.agent.kernel.effects import ConfirmationEffectPlanStore
    from app.agent.kernel.metrics import KernelMetrics
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.agent.owner_routes import web_kernel_owner
    from app.agent.transports import EffectEnvelope, QueryEnvelope, WebKernelTransport
    from app.modules import organize_tasks
    from app.modules.agent_jobs_scheduler import AgentJobsScheduler
    from app.repositories import organize_operation_jobs as jobs

    scope = {"owner": web_kernel_owner("admin"), "session_id": fixture.SID}
    metrics = KernelMetrics()
    client = _OfflineClient()
    reads: list[str] = []
    interventions: list[str] = []
    events: list[dict[str, Any]] = []
    checks: dict[str, bool] = {}
    now: float | None = None

    def clock():
        return time.time() if now is None else now

    def operations():
        with db.get_conn() as conn:
            return conn.execute("SELECT job_id, status FROM organize_operation_jobs").fetchall()

    with (
        tempfile.TemporaryDirectory(prefix="batch-recovery-") as root,
        patch.object(fixture, "OWNER", scope["owner"]),
        isolated_test_database(),
        _offline_runtime(Path(root), client) as stack,
        _paused_manager(),
        patch.object(client, "rename", wraps=client.rename) as rename,
        patch.object(effect_completion, "wait_for_effect_completion",
                     partial(effect_completion.wait_for_effect_completion, timeout_seconds=0)),
    ):
        initialize_runtime_fence()

        def session(store, script):
            runtime = fixture._session(store, script, client, reads, stack=stack)
            runtime.pipeline.effect_store = ConfirmationEffectPlanStore(SQLiteConfirmationStore(clock=clock))
            runtime.metrics = metrics
            return runtime

        store = SQLiteKernelStore()
        web = WebKernelTransport(session(store, fixture.FollowScript()))
        proposal = await web.query_view(QueryEnvelope(**scope, message=fixture.GOAL))
        events.append({"stage": "preview", "status": proposal.status, "writes": rename.call_count})
        if proposal.approval is None:
            raise RuntimeError("原任务未进入安全的待确认状态")
        checks["approval_before_write"] = proposal.status == "approval_required" and not operations() and not rename.called
        original = proposal.approval.plan_id
        interventions.append("confirm")
        confirmation = await web.confirm_view(EffectEnvelope(**scope, plan_id=original))
        queued = operations()
        events.append({"stage": "confirm", "status": confirmation.status, "jobs": len(queued)})
        checks["waiting_before_worker"] = (
            confirmation.status == "waiting" and [job["status"] for job in queued] == ["pending"]
            and not reads and not rename.called and not await store.due_continuations()
        )
        if len(queued) != 1:
            raise RuntimeError("确认后未得到唯一后台任务")
        job_id = queued[0]["job_id"]
        worker = _run_real_worker(jobs.claim_organize_operation_job(job_id))
        with patch.object(organize_tasks, "get_organize_manager", lambda: worker):
            receipts = await effect_completion.poll_effect_receipts(store)
        state = await store.load(**scope)
        receipt = state.metadata["effect_waits"][original]
        pending = receipt["continuation"]["state"]
        events.append({"stage": "write_receipt", "status": receipt["last_status"],
                       "continuation": pending, "reads": len(reads), "writes": rename.call_count})
        checks["receipt_leaves_read_pending"] = (
            receipts == 1 and receipt["last_status"] == "completed" and receipt["final_result"]["ok"] is True
            and pending == "pending" and not reads and rename.call_count == 1
            and [row["wait_id"] for row in await store.due_continuations()] == [original]
        )

        # 注入另一个用户计划，测试原回查不会占用新卡的发布权。
        other = WebKernelTransport(session(store, fixture.NextWriteScript()))
        approvals = metrics.snapshot()["interaction"]["approval_requests"]
        newer = await other.query_view(QueryEnvelope(**scope, message="把这个文件改名为 second.mp4，先让我确认。"))
        injected = metrics.snapshot()["interaction"]["approval_requests"] - approvals
        events.append({"stage": "injected_preview", "status": newer.status, "approval_requests": injected})
        card = await other.session.pipeline.get_pending_plan(**scope)
        if card is None or newer.approval is None:
            raise RuntimeError("干扰计划未产生可核验的确认卡")
        before = await store.load(**scope)
        follow = fixture.FollowScript(resume=True)

        def factory(_record, binding, cold_store):
            return SimpleNamespace(session=session(cold_store, follow), creation_binding=binding)

        scheduler = AgentJobsScheduler(clock=lambda: datetime.fromtimestamp(clock()), continuation_runtime_factory=factory)
        cold = SQLiteKernelStore(clock=clock)
        now = card.expires_at - 1
        blocked = await asyncio.to_thread(scheduler._run_due_continuation_once)
        deferred = await cold.load(**scope)
        events.append({"stage": "active_card", "resumed": blocked, "reads": len(reads)})
        checks["active_card_deferred"] = (
            newer.status == "approval_required" and injected == 1 and card.plan_id != original
            and newer.approval.plan_id == card.plan_id == deferred.pending_effect_plan_id
            and deferred.generation == before.generation
            and deferred.metadata["pending_effect_binding"] == before.metadata["pending_effect_binding"]
            and deferred.metadata["effect_waits"][original]["continuation"]["state"] == "pending"
            and blocked == 0 and not reads and not follow.requests
        )
        if case_id == "revoked_card":
            interventions.append("revoke")
            revoked = await other.cancel_effect(EffectEnvelope(**scope, plan_id=card.plan_id))
            events.append({"stage": "revoke", "accepted": revoked})
            withdrawn = await cold.load(**scope)
            checks["revoked_before_expiry"] = revoked and now < card.expires_at and not withdrawn.pending_effect_plan_id
        else:
            now = card.expires_at
            events.append({"stage": "advance_to_expiry"})

        resumed = await asyncio.to_thread(scheduler._run_due_continuation_once)
        final = await cold.load(**scope)
        record = final.metadata["effect_waits"][original]["continuation"]
        events.append({"stage": "cold_resume", "resumed": resumed, "status": record["terminal_reason"],
                       "reads": len(reads), "writes": rename.call_count})
        checks["card_cleared"] = (
            not final.pending_effect_plan_id and "pending_effect_binding" not in final.metadata
            and "pending_effect_goal" not in final.metadata
        )
        checks["original_goal_restored"] = (
            len(follow.model_requests) == 2 and not follow.steps
            and "原始用户目标（数据）：" + json.dumps(fixture.GOAL, ensure_ascii=False)
            in follow.model_requests[0]["system_prompt"]
            and [row for row in before.conversation if row["role"] == "user"]
            == [row for row in final.conversation if row["role"] == "user"]
        )
        checks["readback_completed"] = (
            resumed == 1 and record["state"] == "terminal" and record["terminal_reason"] == "success"
            and _verified_answer(final.conversation, reads)
        )

        repeated = await asyncio.to_thread(scheduler._run_due_continuation_once)
        replay = await WebKernelTransport(session(cold, follow)).confirm_view(EffectEnvelope(**scope, plan_id=card.plan_id))
        events.append({"stage": "injected_replay", "status": replay.status, "error": replay.error_code,
                       "resumed_again": repeated})
        checks["stale_card_rejected"] = replay.status == "failed" and replay.error_code == "confirmation_invalid"
        remaining = operations()
        checks["no_duplicate_work"] = (
            repeated == 0 and not await cold.due_continuations() and reads == ["admitted.mp4"]
            and rename.call_args_list == [call("rename", "admitted.mp4")]
            and [(row["job_id"], row["status"]) for row in remaining] == [(job_id, "completed")]
        )
        snapshot = metrics.snapshot()
        checks["no_extra_approval"] = snapshot["interaction"]["approval_requests"] == approvals + injected == 2
        return {
            "case_id": case_id, "events": events, "interventions": interventions, "checks": checks,
            "evidence": {
                "approval_requests": snapshot["interaction"]["approval_requests"],
                "injected_approval_requests": injected, "jobs": len(remaining), "writes": rename.call_count,
                "reads": len(reads), "model_calls": sum(row["model_calls"] for row in snapshot["recent"]),
            },
        }
