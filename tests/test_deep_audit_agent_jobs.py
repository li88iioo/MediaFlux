"""本轮 Agent jobs 的业务结果验收：每类独立可运行，无真实 Provider。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from app import database as db
from app.repositories import agent_library_patrol as agent_library_patrol_repo
from app.repositories import agent_jobs as agent_jobs_repo
from app.modules.library_patrol import empty_patrol_projection
from app.modules.library_audit_jobs import (
    audit_job,
    prepare_start_audit,
    start_audit,
)
from app.modules.episode_audit import EpisodeAuditResult
from app.modules.agent_jobs_scheduler import AgentJobsScheduler
from app.modules.agent_library_patrol_scheduler import AgentLibraryPatrolScheduler
from tests.support import isolated_test_database

AS_OF = "2026-09-07"
OWNER = "deep-audit-owner"
NOW = datetime(2099, 1, 1)


@pytest.fixture(autouse=True)
def isolated_jobs():
    with (
        isolated_test_database(),
        patch("socket.socket.connect", side_effect=AssertionError("禁止实际网络连接")),
    ):
        yield


def create_job():
    row, created = agent_jobs_repo.create_agent_job(
        owner=OWNER,
        job_type="library_episode_audit",
        dedupe_key=f"{AS_OF}:2",
        input_json=json.dumps({"as_of": AS_OF, "max_series": 2}),
        checkpoint_json=json.dumps({"as_of": AS_OF, "cursor": "", "stall_attempts": 0}),
        projection_json=json.dumps(empty_patrol_projection(as_of=AS_OF)),
    )
    assert created
    return str(row["job_id"])


def batch(*, checked=1, missing=0, cursor="", status=None):
    status = status or ("updates_available" if missing else "up_to_date")
    return EpisodeAuditResult(
        True,
        status,
        "已核对",
        data={
            "as_of": AS_OF,
            "max_series": 2,
            "checked_series_count": checked,
            "mapped_series_count": checked,
            "unmapped_series_count": 0,
            "updates_available_count": int(bool(missing)),
            "missing_episode_count": missing,
            "inconclusive_count": 0,
            "findings": [],
            "findings_truncated": bool(missing),
            "continuation_pending": bool(cursor),
            "last_processed_tmdb_id": cursor,
            "stalled_tmdb_id": "",
        },
    )


def run_worker(executor):
    worker = AgentJobsScheduler(audit_executor=executor, clock=lambda: NOW)
    assert worker.run_once() == 1
    return worker


def load(job_id):
    row = agent_jobs_repo.get_agent_job(owner=OWNER, job_id=job_id)
    assert row is not None
    return dict(row)


def test_normal_confirmed_audit_has_persisted_business_receipt():
    context = OWNER
    arguments = {"as_of": AS_OF, "max_series": 2}
    preview, fingerprint = prepare_start_audit(owner=context, **arguments)
    assert preview["ok"] and preview["status"] == "confirmation_required"
    with patch("app.modules.agent_jobs_scheduler.get_agent_jobs_scheduler") as scheduler:
        accepted = start_audit(owner=context, expected_snapshot=fingerprint, **arguments)
    assert accepted["ok"] and accepted["status"] == "accepted"
    assert accepted["data"]["created"] is True
    scheduler.return_value.wake.assert_called_once()
    job_id = accepted["data"]["job_id"]
    clock = Mock(return_value=NOW)

    def finish_audit(_arguments):
        clock.return_value += timedelta(seconds=17)
        return batch(checked=2)

    executor = Mock(side_effect=finish_audit)
    assert AgentJobsScheduler(audit_executor=executor, clock=clock).run_once() == 1
    executor.assert_called_once_with({**arguments, "after_tmdb_id": ""})
    assert load(job_id)["status"] == "succeeded"
    receipt = audit_job(owner=context, **{"job_id": job_id, "limit": 5})
    assert receipt["ok"] and receipt["status"] == "up_to_date"
    assert receipt["data"]["finished_at"] == clock.return_value.astimezone().isoformat()
    assert "2" in receipt["summary"]


@pytest.mark.parametrize("missing, returned", [(20, 1), (21, 0)])
def test_job_distinguishes_full_scan_from_bounded_episode_sample(missing, returned):
    job_id = create_job()
    result = batch(missing=missing)
    result.data.update(
        findings_truncated=False,
        findings=[{
            "status": "updates_available", "title": "长篇", "tmdb_id": "101",
            "missing_count": missing,
            "missing_sample": [{"season": 1, "episode": e} for e in range(1, 21)],
            "missing_sample_truncated": missing > 20,
        }],
    )
    run_worker(Mock(return_value=result))
    data = audit_job(owner=OWNER, job_id=job_id)["data"]
    assert data["coverage_complete"] and data["missing_episode_count"] == missing
    assert data["findings_returned"] == returned
    assert data["findings_complete"] is (missing == 20)
    assert data["findings_total"] == (1 if returned else None)
    assert json.loads(load(job_id)["projection_json"])["findings_truncated"] is (missing > 20)


def checkpointed_job(*, checked=2, missing=3):
    """让真实调度器持久化游标、统计和来源，重启时不重新推断旧断点的归属。"""
    job_id = create_job()
    first = Mock(return_value=batch(checked=checked, missing=missing, cursor="100"))
    run_worker(first)
    first.assert_called_once_with({"as_of": AS_OF, "max_series": 2, "after_tmdb_id": ""})
    row = load(job_id)
    assert row["status"] == "pending" and row["progress_current"] == checked
    checkpoint = json.loads(row["checkpoint_json"])
    assert checkpoint["cursor"] == "100" and checkpoint["source_revision"]
    return job_id


def test_batch_cross_module_accumulates_prior_findings_after_restart():
    job_id = checkpointed_job()
    second = Mock(return_value=batch(checked=1))
    worker = run_worker(second)  # 新 worker 实例只能从 SQLite 恢复上一批。
    second.assert_called_once_with(
        {"as_of": AS_OF, "max_series": 2, "after_tmdb_id": "100"}
    )
    row = load(job_id)
    assert row["status"] == "succeeded" and row["progress_current"] == 3
    projection = json.loads(row["projection_json"])
    assert projection["missing_episode_count"] == 3
    assert projection["updates_available_count"] == 1
    assert projection["patrol_status"] == "updates_available"
    receipt = audit_job(owner=OWNER, **{"job_id": job_id, "limit": 5})
    assert receipt["status"] == "updates_available"
    assert worker.run_once() == 0


def test_restarted_job_never_spends_one_series_retries_on_its_successor():
    # 仅模拟有次数但缺作品编号的记录，保留首批真实的来源和统计。
    job_id = checkpointed_job(checked=1, missing=0)
    checkpoint = json.loads(load(job_id)["checkpoint_json"])
    checkpoint["stall_attempts"] = 2
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(checkpoint), job_id))
    db.init_db()
    for tmdb_id, attempts in (("101", 1), ("101", 2), ("202", 1)):
        stalled = batch(checked=0, cursor="100", status="inconclusive")
        stalled.data["stalled_tmdb_id"] = tmdb_id
        executor = Mock(return_value=stalled)
        run_worker(executor)
        executor.assert_called_once_with({"as_of": AS_OF, "max_series": 2, "after_tmdb_id": "100"})
        assert json.loads(load(job_id)["checkpoint_json"])["stall_attempts"] == attempts
        visible = audit_job(owner=OWNER, job_id=job_id)["data"]
        assert visible["projection_valid"] and visible["progress_current"] == 1
        assert "stalled_tmdb_id" not in visible
    recovered = Mock(return_value=batch())
    run_worker(recovered)
    assert recovered.call_args.args[0]["after_tmdb_id"] == "100"
    data = audit_job(owner=OWNER, job_id=job_id)["data"]
    assert data["coverage_complete"] and data["checked_series_count"] == 2


def test_restart_repeat_cancelled_batch_never_publishes_or_reexecutes():
    job_id = create_job()

    def cancel_during_batch(_arguments):
        row, outcome = agent_jobs_repo.cancel_agent_job(owner=OWNER, job_id=job_id)
        assert row is not None
        assert outcome == "requested" and row["cancel_requested"] == 1
        return batch(checked=2, missing=3, cursor="100")

    executor = Mock(side_effect=cancel_during_batch)
    run_worker(executor)
    assert load(job_id)["status"] == "cancelled"
    assert load(job_id)["progress_current"] == 0
    db.init_db()
    restart = AgentJobsScheduler(audit_executor=executor, clock=lambda: NOW)
    assert restart.run_once() == 0 and restart.run_once() == 0
    assert executor.call_count == 1


def test_history_valid_checkpoint_preserves_prior_missing_count():
    job_id = checkpointed_job()
    # 在第二批领取后中断，启动恢复必须收回旧租约并从同一游标接续。
    claimed = agent_jobs_repo.claim_due_agent_job(job_type="library_episode_audit", current_time=str(NOW))
    assert claimed is not None and claimed["job_id"] == job_id
    db.init_db()
    assert load(job_id)["status"] == "retry_wait"
    executor = Mock(return_value=batch(checked=1))
    run_worker(executor)
    executor.assert_called_once_with({"as_of": AS_OF, "max_series": 2, "after_tmdb_id": "100"})
    row = load(job_id)
    assert row["status"] == "succeeded" and row["lease_generation"] > claimed["lease_generation"]
    projection = json.loads(row["projection_json"])
    assert projection["checked_series_count"] == 3
    assert projection["missing_episode_count"] == 3
    assert projection["patrol_status"] == "updates_available"


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"as_of": AS_OF},
        {**empty_patrol_projection(as_of="2026-09-06"), "checked_series_count": 2},
    ],
)
def test_history_missing_progress_cannot_resume_past_unverified_series(invalid):
    """旧/损坏进度不可直接清零但保留游标，否则遗漏前批并误报完整。"""
    job_id = checkpointed_job()
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_jobs SET projection_json=? WHERE job_id=?", (json.dumps(invalid), job_id))
    db.init_db()
    executor = Mock(return_value=batch(checked=1))
    run_worker(executor)
    row = load(job_id)
    assert row["status"] != "succeeded", "失去前批历史后不能仅凭尾批宣告全库完整"
    assert row["error_code"] and row["status"] == "retry_wait"
    assert json.loads(row["projection_json"]) == invalid
    executor.assert_not_called()


def test_history_job_without_source_cannot_reuse_a_valid_cursor():
    job_id = checkpointed_job()
    checkpoint = json.loads(load(job_id)["checkpoint_json"])
    del checkpoint["source_revision"]
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(checkpoint), job_id))
    db.init_db()
    executor = Mock()
    run_worker(executor)
    executor.assert_not_called()
    row = load(job_id)
    assert row["status"] == "failed" and row["error_code"] == "MediaSourcesChanged"
    assert not audit_job(owner=OWNER, job_id=job_id)["data"]["coverage_complete"]


def run_patrol(executor, *, now=NOW):
    worker = AgentLibraryPatrolScheduler(audit_executor=executor, clock=lambda: now)
    assert worker.run_once() == 1
    row = agent_library_patrol_repo.get_agent_library_patrol()
    assert row is not None
    return row


@pytest.fixture
def patrol_cycle(monkeypatch):
    monkeypatch.setenv("AGENT_LIBRARY_PATROL_ENABLED", "true")
    monkeypatch.setenv("AGENT_LIBRARY_PATROL_MAX_SERIES", "2")
    monkeypatch.setenv("AGENT_LIBRARY_PATROL_NOTIFY_ENABLED", "false")
    first = Mock(return_value=(batch(checked=2, missing=3, cursor="100"), 0))
    row = run_patrol(first, now=datetime.fromisoformat(AS_OF))
    first.assert_called_once_with({"as_of": AS_OF, "max_series": 2})
    assert row["cycle_as_of"] == AS_OF and row["cycle_cursor_tmdb_id"] == "100"
    assert json.loads(row["cycle_accumulator_json"])["source_revision"]
    return row


def test_history_scheduled_patrol_missing_progress_never_publishes_completion(patrol_cycle):
    """来源有效但丢失累计进度时，不得读尾批或发布完成。"""
    saved = json.loads(patrol_cycle["cycle_accumulator_json"])
    missing = json.dumps({"source_revision": saved["source_revision"]})
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_library_patrol SET cycle_accumulator_json=?", (missing,))
    db.init_db()
    executor = Mock(return_value=(batch(checked=1), 0))
    row = run_patrol(executor)
    assert row["outcome"] != "up_to_date"
    assert row["error_type"] and row["status"] == "retry_wait"
    assert row["cycle_cursor_tmdb_id"] == "100"
    assert row["cycle_accumulator_json"] == missing
    assert row["cycle_run_id"] == patrol_cycle["cycle_run_id"]
    run = db.get_task_run(row["cycle_run_id"])
    assert run is not None and run["status"] == "queued" and not run["finished_at"]
    executor.assert_not_called()


def test_history_scheduled_patrol_valid_progress_preserves_prior_findings(patrol_cycle):
    claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=str(NOW))
    assert claimed is not None and claimed["cycle_run_id"] == patrol_cycle["cycle_run_id"]
    db.init_db()
    executor = Mock(return_value=(batch(checked=1), 0))
    row = run_patrol(executor)
    executor.assert_called_once_with(
        {"as_of": AS_OF, "max_series": 2, "after_tmdb_id": "100"}
    )
    assert row["outcome"] == "updates_available"
    assert row["checked_series_count"] == 3 and row["missing_episode_count"] == 3
    assert row["cycle_cursor_tmdb_id"] == ""
    run = db.get_task_run(patrol_cycle["cycle_run_id"])
    assert run is not None and run["status"] == "updates_available"


def test_history_scheduled_patrol_without_source_restarts_from_first_series(patrol_cycle):
    saved = json.loads(patrol_cycle["cycle_accumulator_json"])
    del saved["source_revision"]
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_library_patrol SET cycle_accumulator_json=?", (json.dumps(saved),))
    db.init_db()
    next_day = datetime.fromisoformat(AS_OF) + timedelta(days=1)
    fresh = batch(checked=1)
    fresh.data["as_of"] = next_day.date().isoformat()
    executor = Mock(return_value=(fresh, 0))
    reset = run_patrol(executor, now=next_day)
    executor.assert_not_called()
    assert reset["cycle_cursor_tmdb_id"] == "" and reset["cycle_accumulator_json"] == "{}"
    old = db.get_task_run(patrol_cycle["cycle_run_id"])
    assert old is not None and old["status"] == "cancelled"
    row = run_patrol(executor, now=next_day)
    executor.assert_called_once_with({"as_of": next_day.date().isoformat(), "max_series": 2})
    assert row["outcome"] == "up_to_date" and row["as_of"] == next_day.date().isoformat()
    assert row["checked_series_count"] == 1 and row["missing_episode_count"] == 0
