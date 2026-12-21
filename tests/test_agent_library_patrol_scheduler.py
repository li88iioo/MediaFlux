"""Agent 持久化全库缺集巡检的状态机与安全投影测试。"""

from __future__ import annotations
from dataclasses import asdict
from starlette.responses import JSONResponse
from starlette.requests import Request
from typing import cast

import json
import unittest
import unittest.mock
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import database as db
from app.defaults import DEFAULT_BOOL_CONFIG_VALUES
from app.repositories import agent_library_patrol as agent_library_patrol_repo
from app.modules.library_patrol import patrol_status
from app.modules.episode_audit import EpisodeAuditResult
from app.modules.agent_library_patrol_scheduler import AgentLibraryPatrolScheduler
from app.modules import telegram_notification_center as notification_center
from app.modules import telegram_notification_policy as notification_policy
from app.notifier import TelegramSendResult
from app.routes.api import save_config
from tests.support import IsolatedDatabaseTestCase, authenticated_session, preserve_web_auth_config


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _patrol_result(*, status: str = "updates_available", ok: bool = True) -> EpisodeAuditResult:
    return EpisodeAuditResult(
        ok,
        status,
        "巡检完成",
        data={
            "as_of": "2026-08-03",
            "checked_series_count": 8,
            "updates_available_count": 1,
            "missing_episode_count": 2,
            "inconclusive_count": 0,
            "unmapped_series_count": 0,
            "findings_truncated": False,
            "findings": [
                {
                    "title": "The Show",
                    "tmdb_id": "12345",
                    "status": "updates_available",
                    "missing_count": 2,
                    "missing_sample": [
                        {"season": 2, "episode": 3},
                        {"season": 2, "episode": 4},
                    ],
                    "missing_sample_truncated": False,
                    "server_url": "https://private.invalid?token=SECRET",
                    "path": "/volume/private",
                }
            ],
            "sources": [{"url": "https://private.invalid", "token": "SECRET"}],
        },
    )


def _recurring_patrol_results() -> list[tuple[EpisodeAuditResult, int]]:
    recovered = _patrol_result(status="up_to_date")
    recovered.data.update(updates_available_count=0, missing_episode_count=0, findings=[])
    return [(_patrol_result(), 10), (recovered, 10), (_patrol_result(), 10)]


class AgentLibraryPatrolConfigTests(unittest.TestCase):
    @staticmethod
    def _request():
        return SimpleNamespace(
            session=authenticated_session(),
            app=SimpleNamespace(
                state=SimpleNamespace(
                    background_services_enabled=False, media_proxy_manager=None
                )
            ),
        )

    def test_config_accepts_bounded_values_and_reloads_scheduler(self):
        scheduler = Mock()
        payload = {
            "AGENT_LIBRARY_PATROL_ENABLED": "1",
            "AGENT_LIBRARY_PATROL_NOTIFY_ENABLED": "1",
            "AGENT_LIBRARY_PATROL_INTERVAL_HOURS": "12",
            "AGENT_LIBRARY_PATROL_MAX_SERIES": "80",
        }
        with (
            patch("app.routes.api.config.get", side_effect=preserve_web_auth_config(lambda _key, default="": "")),
            patch("app.routes.api.config.set_and_save") as persist,
            patch("app.services.clear_dashboard_cache"),
            patch(
                "app.modules.agent_library_patrol_scheduler.get_agent_library_patrol_scheduler",
                return_value=scheduler,
            ),
        ):
            response = save_config(cast(Request, self._request()), payload)
        self.assertEqual(response, {"success": True})
        persist.assert_called_once_with(payload)
        scheduler.reload.assert_called_once_with(immediate=False)

    def test_config_rejects_invalid_boolean_without_persisting(self):
        for key in (
            "AGENT_LIBRARY_PATROL_ENABLED",
            "AGENT_LIBRARY_PATROL_NOTIFY_ENABLED",
        ):
            with (
                self.subTest(key=key),
                patch("app.routes.api.config.get", side_effect=preserve_web_auth_config(lambda _key, default="": "")),
                patch("app.routes.api.config.set_and_save") as persist,
            ):
                response = save_config(cast(Request, self._request()), {key: "enabled"})
            assert isinstance(response, JSONResponse)
            self.assertEqual(response.status_code, 400)
            persist.assert_not_called()

    def test_config_rejects_out_of_range_values_without_persisting(self):
        for payload in (
            {"AGENT_LIBRARY_PATROL_INTERVAL_HOURS": "0"},
            {"AGENT_LIBRARY_PATROL_INTERVAL_HOURS": "169"},
            {"AGENT_LIBRARY_PATROL_MAX_SERIES": "0"},
            {"AGENT_LIBRARY_PATROL_MAX_SERIES": "101"},
        ):
            with (
                self.subTest(payload=payload),
                patch("app.routes.api.config.get", side_effect=preserve_web_auth_config(lambda _key, default="": "")),
                patch("app.routes.api.config.set_and_save") as persist,
            ):
                response = save_config(cast(Request, self._request()), payload)
            assert isinstance(response, JSONResponse)
            self.assertEqual(response.status_code, 400)
            persist.assert_not_called()


class AgentLibraryPatrolDatabaseTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM agent_maintenance")
            conn.execute("DELETE FROM agent_library_patrol_notification_outbox")
            conn.execute("DELETE FROM agent_library_patrol")

    def test_singleton_claim_and_generation_cas(self):
        first = agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        second = agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-04 12:00:00")
        self.assertEqual(first["patrol_key"], "default")
        self.assertEqual(second["next_run_at"], "2026-08-03 12:00:00")
        claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        assert claimed is not None
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["lease_generation"], 1)
        self.assertIsNone(
            agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        )
        self.assertTrue(
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending",
                outcome="up_to_date",
                attempts=0,
                next_run_at="2026-08-04 12:00:00",
                expected_lease_generation=1,
                last_finished_at="2026-08-03 12:00:01",
            )
        )
        self.assertFalse(
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending",
                outcome="up_to_date",
                attempts=0,
                next_run_at="2026-08-04 12:00:00",
                expected_lease_generation=1,
                last_finished_at="2026-08-03 12:00:01",
            )
        )

    def test_stale_lease_is_reclaimed_and_old_worker_cannot_finish(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        old_job = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE agent_library_patrol SET updated_at=? WHERE patrol_key='default'",
                ("2026-08-03 11:00:00",),
            )
        new_job = agent_library_patrol_repo.claim_due_agent_library_patrol(
            current_time="2026-08-03 12:31:00", stale_before="2026-08-03 12:01:00"
        )
        assert old_job is not None
        self.assertEqual(old_job["lease_generation"], 1)
        assert new_job is not None
        self.assertEqual(new_job["lease_generation"], 2)
        self.assertFalse(
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending",
                outcome="up_to_date",
                attempts=0,
                next_run_at="2026-08-04 12:31:00",
                expected_lease_generation=old_job["lease_generation"],
            )
        )
        self.assertTrue(
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending",
                outcome="up_to_date",
                attempts=0,
                next_run_at="2026-08-04 12:31:00",
                expected_lease_generation=new_job["lease_generation"],
            )
        )

    def test_reschedule_moves_non_running_task_but_not_active_lease(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-04 12:00:00")
        self.assertTrue(
            agent_library_patrol_repo.reschedule_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        )
        get_agent_library_patrol_result = agent_library_patrol_repo.get_agent_library_patrol()
        assert get_agent_library_patrol_result is not None
        self.assertEqual(
            get_agent_library_patrol_result["next_run_at"], "2026-08-03 12:00:00"
        )
        running = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        assert (running) is not None
        self.assertFalse(
            agent_library_patrol_repo.reschedule_agent_library_patrol(next_run_at="2026-08-03 11:00:00")
        )
        get_agent_library_patrol_result_2 = agent_library_patrol_repo.get_agent_library_patrol()
        assert get_agent_library_patrol_result_2 is not None
        self.assertEqual(get_agent_library_patrol_result_2["status"], "running")

    def test_cancel_running_lease_invalidates_old_worker(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        job = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        assert job is not None
        self.assertTrue(
            agent_library_patrol_repo.cancel_agent_library_patrol_lease(
                next_run_at="2026-08-03 12:00:01",
                expected_lease_generation=job["lease_generation"],
            )
        )
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["lease_generation"], job["lease_generation"] + 1)
        self.assertFalse(
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending",
                outcome="up_to_date",
                attempts=0,
                next_run_at="2026-08-04 12:00:00",
                expected_lease_generation=job["lease_generation"],
            )
        )

    def test_notification_outbox_claim_retry_and_sent_use_generation_cas(self):
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO agent_library_patrol_notification_outbox(result_revision,fingerprint,outcome,payload_json,next_attempt_at,created_at,updated_at) VALUES(1,?,'updates_available','{}',?,?,?)",
                (
                    "a" * 64,
                    "2026-08-03 12:00:00",
                    "2026-08-03 12:00:00",
                    "2026-08-03 12:00:00",
                ),
            )
        first = agent_library_patrol_repo.claim_due_agent_library_patrol_notification(
            current_time="2026-08-03 12:00:00"
        )
        assert first is not None
        self.assertEqual(first["status"], "sending")
        self.assertEqual(first["lease_generation"], 1)
        self.assertIsNone(
            agent_library_patrol_repo.claim_due_agent_library_patrol_notification(
                current_time="2026-08-03 12:00:00"
            )
        )
        self.assertTrue(
            agent_library_patrol_repo.retry_agent_library_patrol_notification(
                first["id"],
                expected_lease_generation=first["lease_generation"],
                next_attempt_at="2026-08-03 12:01:00",
                error_type="RuntimeError: token=SECRET",
            )
        )
        second = agent_library_patrol_repo.claim_due_agent_library_patrol_notification(
            current_time="2026-08-03 12:01:00"
        )
        assert second is not None
        self.assertEqual(second["lease_generation"], 2)
        self.assertFalse(
            agent_library_patrol_repo.complete_agent_library_patrol_notification(
                first["id"], expected_lease_generation=first["lease_generation"]
            )
        )
        self.assertTrue(
            agent_library_patrol_repo.complete_agent_library_patrol_notification(
                second["id"],
                expected_lease_generation=second["lease_generation"],
                sent_at="2026-08-03 12:01:01",
            )
        )
        row = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["attempts"], 1)
        self.assertNotIn("SECRET", row["last_error_type"] or "")

    def test_retention_purges_only_expired_terminal_notifications(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-04 12:00:00")
        rows = (
            (1, "sent", "2026-07-20 12:00:00", "2026-07-20 12:00:00"),
            (2, "sent", None, "2026-07-20 12:00:00"),
            (3, "discarded", None, "2026-07-20 12:00:00"),
            (4, "sent", "2026-07-27 12:00:00", "2026-07-27 12:00:00"),
            (5, "discarded", None, "2026-08-02 12:00:00"),
            (9, "discarded", None, "2026-07-27 12:00:00"),
            (6, "pending", None, "2026-07-01 12:00:00"),
            (7, "sending", None, "2026-07-01 12:00:00"),
            (8, "retry_wait", None, "2026-07-01 12:00:00"),
        )
        with db.get_conn() as conn:
            for revision, status, sent_at, updated_at in rows:
                conn.execute(
                    "INSERT INTO agent_library_patrol_notification_outbox(result_revision,fingerprint,outcome,payload_json,status,next_attempt_at,sent_at,created_at,updated_at) VALUES(?,?,?,'{}',?,?,?,?,?)",
                    (
                        revision,
                        f"{revision:064d}",
                        "updates_available",
                        status,
                        "2026-09-01 12:00:00"
                        if status != "sending"
                        else "2026-07-01 12:00:00",
                        sent_at,
                        updated_at,
                        updated_at,
                    ),
                )
        deleted = db.purge_expired_agent_task_history(
            current_time="2026-08-03 12:00:00",
            next_cleanup_at="2026-08-04 12:00:00",
            terminal_before="2026-07-27 12:00:00",
            limit_per_table=50,
        )
        self.assertTrue(deleted["performed"])
        self.assertEqual(deleted["download_verifications"], 0)
        self.assertEqual(deleted["patrol_notification_outbox"], 3)
        remaining = {
            int(row["result_revision"]): str(row["status"])
            for row in agent_library_patrol_repo.list_agent_library_patrol_notifications()
        }
        self.assertEqual(
            remaining,
            {
                4: "sent",
                5: "discarded",
                9: "discarded",
                6: "pending",
                7: "sending",
                8: "retry_wait",
            },
        )
        assert (agent_library_patrol_repo.get_agent_library_patrol()) is not None
        recovered = agent_library_patrol_repo.claim_due_agent_library_patrol_notification(
            current_time="2026-08-03 12:00:00", stale_before="2026-08-03 11:58:00"
        )
        self.assertIsNone(recovered)
        rows_by_revision = {
            int(row["result_revision"]): row
            for row in agent_library_patrol_repo.list_agent_library_patrol_notifications()
        }
        self.assertEqual(rows_by_revision[7]["status"], "discarded")
        self.assertEqual(
            rows_by_revision[7]["last_error_type"], "DeliveryOutcomeUnknown"
        )
        self.assertEqual(rows_by_revision[7]["payload_json"], "")

    def test_init_recovers_interrupted_notification_sender(self):
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO agent_library_patrol_notification_outbox(result_revision,fingerprint,outcome,payload_json,status,lease_generation,next_attempt_at,created_at,updated_at) VALUES(1,?,'updates_available','{}','sending',1,?,?,?)",
                (
                    "b" * 64,
                    "2026-08-03 12:00:00",
                    "2026-08-03 12:00:00",
                    "2026-08-03 12:00:00",
                ),
            )
        db.init_db()
        row = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(row["status"], "discarded")
        self.assertEqual(row["lease_generation"], 2)
        self.assertEqual(row["last_error_type"], "DeliveryOutcomeUnknown")

    def test_init_recovers_interrupted_running_patrol(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        assert claimed is not None
        self.assertEqual(claimed["lease_generation"], 1)
        db.init_db()
        recovered = agent_library_patrol_repo.get_agent_library_patrol()
        assert recovered is not None
        self.assertEqual(recovered["status"], "retry_wait")
        self.assertEqual(recovered["lease_generation"], 2)

    def test_continuation_progress_survives_database_recovery(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        accumulator = {
            "as_of": "2026-08-03",
            "patrol_status": "inconclusive",
            "findings_truncated": False,
            "checked_series_count": 2,
            "updates_available_count": 0,
            "missing_episode_count": 0,
            "inconclusive_count": 0,
            "unmapped_series_count": 0,
            "options": [],
        }
        assert claimed is not None
        self.assertTrue(
            agent_library_patrol_repo.continue_agent_library_patrol(
                expected_lease_generation=claimed["lease_generation"],
                next_run_at="2026-08-03 12:00:01",
                cycle_as_of="2026-08-03",
                cycle_cursor_tmdb_id="12345",
                cycle_accumulator_json=json.dumps(accumulator),
                cycle_started_at="2026-08-03 12:00:00",
            )
        )
        db.init_db()
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["cycle_cursor_tmdb_id"], "12345")
        self.assertEqual(
            json.loads(row["cycle_accumulator_json"])["checked_series_count"], 2
        )

    def test_continuation_rejects_rollback_or_unmarked_stall(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        accumulator = {
            "as_of": "2026-08-03",
            "patrol_status": "inconclusive",
            "findings_truncated": False,
            "checked_series_count": 1,
            "updates_available_count": 0,
            "missing_episode_count": 0,
            "inconclusive_count": 0,
            "unmapped_series_count": 0,
            "options": [],
        }
        assert claimed is not None
        self.assertTrue(
            agent_library_patrol_repo.continue_agent_library_patrol(
                expected_lease_generation=claimed["lease_generation"],
                next_run_at="2026-08-03 12:00:01",
                cycle_as_of="2026-08-03",
                cycle_cursor_tmdb_id="12345",
                cycle_accumulator_json=json.dumps(accumulator),
            )
        )
        claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:01")
        assert claimed is not None
        self.assertFalse(
            agent_library_patrol_repo.continue_agent_library_patrol(
                expected_lease_generation=claimed["lease_generation"],
                next_run_at="2026-08-03 12:00:02",
                cycle_as_of="2026-08-03",
                cycle_cursor_tmdb_id="12345",
                cycle_accumulator_json=json.dumps(accumulator),
            )
        )


class AgentLibraryPatrolSchedulerTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM telegram_notification_outbox")
            conn.execute("DELETE FROM agent_library_patrol_notification_outbox")
            conn.execute("DELETE FROM agent_library_patrol")
        self.clock = MutableClock(datetime(2026, 8, 3, 12, 0, 0))

    def _config(
        self,
        *,
        enabled: bool = True,
        notify: bool = False,
        hours: int = 24,
        max_series: int = 50,
    ):

        def get_bool(key: str, default: bool | None = None) -> bool:
            if key == "AGENT_LLM_ENABLED":
                return True
            if key == "AGENT_LIBRARY_PATROL_ENABLED":
                return enabled
            if key == "AGENT_LIBRARY_PATROL_NOTIFY_ENABLED":
                return notify
            # 与 config.get_bool 一致：未传默认值时使用登记的权威默认值。
            return DEFAULT_BOOL_CONFIG_VALUES.get(key, False) if default is None else default

        def get_int(key: str, default: int = 0) -> int:
            values = {
                "AGENT_LIBRARY_PATROL_INTERVAL_HOURS": hours,
                "AGENT_LIBRARY_PATROL_MAX_SERIES": max_series,
            }
            return values.get(key, default)

        return patch.multiple(
            "app.modules.agent_library_patrol_scheduler.config",
            get_bool=get_bool,
            get_int=get_int,
        )

    def test_disabled_scheduler_does_not_create_or_execute_patrol(self):
        executor = Mock()
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config(enabled=False):
            self.assertEqual(scheduler.run_once(), 0)
        executor.assert_not_called()
        self.assertIsNone(agent_library_patrol_repo.get_agent_library_patrol())

    def test_reload_reschedules_future_task_immediately_when_enabled(self):
        executor = Mock(return_value=(_patrol_result(status="up_to_date"), 10))
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-10 12:00:00")
        with self._config(enabled=True):
            scheduler.reload()
            get_agent_library_patrol_result_3 = agent_library_patrol_repo.get_agent_library_patrol()
            assert get_agent_library_patrol_result_3 is not None
            self.assertEqual(
                get_agent_library_patrol_result_3["next_run_at"], "2026-08-03 12:00:00"
            )
            self.assertEqual(scheduler.run_once(), 1)
        executor.assert_called_once()

    def test_success_persists_only_safe_projection_and_schedules_next_cycle(self):
        executor = Mock(return_value=(_patrol_result(), 10))
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
        executor.assert_called_once_with({"as_of": "2026-08-03", "max_series": 50})
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["outcome"], "updates_available")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["next_run_at"], "2026-08-04 12:00:00")
        self.assertEqual(row["missing_episode_count"], 2)
        projection = json.loads(row["projection_json"])
        self.assertEqual(projection["options"][0]["episode_sample"], [3, 4])
        serialized = repr(dict(row))
        for secret in ("private.invalid", "token", "/volume/", "server_url", "sources"):
            self.assertNotIn(secret, serialized)

    def test_continuation_persists_cursor_and_accumulates_final_projection(self):
        first = _patrol_result(status="inconclusive", ok=True)
        first.data.update(
            {
                "checked_series_count": 2,
                "updates_available_count": 1,
                "missing_episode_count": 2,
                "continuation_pending": True,
                "last_processed_tmdb_id": "12345",
            }
        )
        second = _patrol_result(status="up_to_date", ok=True)
        second.data.update(
            {
                "checked_series_count": 3,
                "updates_available_count": 0,
                "missing_episode_count": 0,
                "findings": [],
                "continuation_pending": False,
                "last_processed_tmdb_id": "67890",
            }
        )
        executor = Mock(side_effect=[(first, 30000), (second, 10000)])
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
            interim = agent_library_patrol_repo.get_agent_library_patrol()
            assert interim is not None
            self.assertEqual(interim["status"], "pending")
            self.assertEqual(interim["cycle_cursor_tmdb_id"], "12345")
            self.assertEqual(interim["last_finished_at"], None)
            status = patrol_status()
            self.assertTrue(status["data"]["continuation_pending"])
            self.assertEqual(status["data"]["cycle_checked_series_count"], 2)
            self.assertEqual(scheduler.run_once(), 1)
        executor.assert_has_calls(
            [
                unittest.mock.call({"as_of": "2026-08-03", "max_series": 50}),
                unittest.mock.call(
                    {"as_of": "2026-08-03", "max_series": 50, "after_tmdb_id": "12345"}
                ),
            ]
        )
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["outcome"], "updates_available")
        self.assertEqual(row["checked_series_count"], 5)
        self.assertEqual(row["updates_available_count"], 1)
        self.assertEqual(row["missing_episode_count"], 2)
        self.assertEqual(row["cycle_cursor_tmdb_id"], "")
        self.assertEqual(row["cycle_accumulator_json"], "{}")

    def test_stalled_first_item_retries_then_skips_as_inconclusive(self):
        stalled_batches = []
        for _ in range(3):
            result = _patrol_result(status="inconclusive", ok=True)
            result.data.update(
                {
                    "checked_series_count": 0,
                    "updates_available_count": 0,
                    "missing_episode_count": 0,
                    "inconclusive_count": 0,
                    "findings": [],
                    "continuation_pending": True,
                    "last_processed_tmdb_id": "",
                    "stalled_tmdb_id": "12345",
                }
            )
            stalled_batches.append((result, 30000))
        terminal = _patrol_result(status="up_to_date", ok=True)
        terminal.data.update(
            {
                "checked_series_count": 1,
                "updates_available_count": 0,
                "missing_episode_count": 0,
                "inconclusive_count": 0,
                "findings": [],
                "continuation_pending": False,
                "last_processed_tmdb_id": "67890",
                "stalled_tmdb_id": "",
            }
        )
        executor = Mock(side_effect=[*stalled_batches, (terminal, 10000)])
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
            first = agent_library_patrol_repo.get_agent_library_patrol()
            assert first is not None
            self.assertEqual(first["cycle_cursor_tmdb_id"], "")
            self.assertEqual(first["cycle_stall_attempts"], 1)
            status = patrol_status()
            self.assertTrue(status["data"]["continuation_pending"])
            self.assertEqual(status["data"]["cycle_checked_series_count"], 0)
            self.assertEqual(scheduler.run_once(), 1)
            get_agent_library_patrol_result_4 = agent_library_patrol_repo.get_agent_library_patrol()
            assert get_agent_library_patrol_result_4 is not None
            self.assertEqual(get_agent_library_patrol_result_4["cycle_stall_attempts"], 2)
            self.assertEqual(scheduler.run_once(), 1)
            skipped = agent_library_patrol_repo.get_agent_library_patrol()
            assert skipped is not None
            self.assertEqual(skipped["cycle_cursor_tmdb_id"], "12345")
            self.assertEqual(skipped["cycle_stall_attempts"], 0)
            skipped_projection = json.loads(skipped["cycle_accumulator_json"])
            self.assertEqual(skipped_projection["checked_series_count"], 1)
            self.assertEqual(skipped_projection["inconclusive_count"], 1)
            self.assertEqual(scheduler.run_once(), 1)
        executor.assert_has_calls(
            [
                unittest.mock.call({"as_of": "2026-08-03", "max_series": 50}),
                unittest.mock.call({"as_of": "2026-08-03", "max_series": 50}),
                unittest.mock.call({"as_of": "2026-08-03", "max_series": 50}),
                unittest.mock.call(
                    {"as_of": "2026-08-03", "max_series": 50, "after_tmdb_id": "12345"}
                ),
            ]
        )
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["outcome"], "inconclusive")
        self.assertEqual(row["checked_series_count"], 2)
        self.assertEqual(row["inconclusive_count"], 1)

    def test_new_first_item_keeps_its_own_retry_budget_after_restart(self):
        with self._config():
            for tmdb_id in ("101", "101", "202"):
                stalled = _patrol_result(status="inconclusive")
                stalled.data.update(
                    checked_series_count=0, updates_available_count=0,
                    missing_episode_count=0, findings=[], continuation_pending=True,
                    stalled_tmdb_id=tmdb_id, last_processed_tmdb_id="",
                )
                worker = AgentLibraryPatrolScheduler(
                    audit_executor=Mock(return_value=(stalled, 30000)), clock=self.clock
                )
                self.assertEqual(worker.run_once(), 1)
            pending = agent_library_patrol_repo.get_agent_library_patrol()
            assert pending is not None
            self.assertEqual(pending["cycle_cursor_tmdb_id"], "")
            self.assertEqual(pending["cycle_stall_attempts"], 1)
            recovered = Mock(return_value=(_patrol_result(), 10))
            self.assertEqual(AgentLibraryPatrolScheduler(audit_executor=recovered, clock=self.clock).run_once(), 1)
            self.assertNotIn("after_tmdb_id", recovered.call_args.args[0])
            self.assertEqual(patrol_status()["data"]["inconclusive_count"], 0)

    def test_reload_keeps_continuation_progress(self):
        first = _patrol_result(status="inconclusive", ok=True)
        first.data.update(
            {
                "checked_series_count": 2,
                "continuation_pending": True,
                "last_processed_tmdb_id": "12345",
            }
        )
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(first, 30000)), clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
            scheduler.reload()
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["cycle_cursor_tmdb_id"], "12345")
        self.assertEqual(
            json.loads(row["cycle_accumulator_json"])["checked_series_count"], 2
        )

    def test_changed_success_enqueues_once_and_unchanged_result_is_deduplicated(self):
        executor = Mock(return_value=(_patrol_result(), 10))
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config(notify=True):
            self.assertEqual(scheduler.run_once(), 1)
            self.clock.value = datetime(2026, 8, 4, 12, 0, 0)
            self.assertEqual(scheduler.run_once(), 1)
        row = agent_library_patrol_repo.get_agent_library_patrol()
        notifications = agent_library_patrol_repo.list_agent_library_patrol_notifications()
        assert row is not None
        self.assertEqual(row["result_revision"], 1)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["status"], "pending")
        serialized = repr(dict(notifications[0]))
        for secret in (
            "private.invalid",
            "SECRET",
            "/volume/",
            "server_url",
            "sources",
        ):
            self.assertNotIn(secret, serialized)

    def test_initial_up_to_date_establishes_baseline_without_notification(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(status="up_to_date"), 10)),
            clock=self.clock,
        )
        with self._config(notify=True):
            self.assertEqual(scheduler.run_once(), 1)
        get_agent_library_patrol_result_5 = agent_library_patrol_repo.get_agent_library_patrol()
        assert get_agent_library_patrol_result_5 is not None
        self.assertEqual(get_agent_library_patrol_result_5["result_revision"], 1)
        self.assertEqual(agent_library_patrol_repo.list_agent_library_patrol_notifications(), [])

    def test_recurring_findings_are_delivered_and_retry_reuses_the_same_event(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(side_effect=_recurring_patrol_results()), clock=self.clock,
        )
        sender = Mock(return_value=TelegramSendResult(True, message_id=100))
        real_publish = notification_center.publish_notification_event

        def publish_then_lose_ack(*args, **kwargs):
            assert real_publish(*args, **kwargs).delivered
            raise RuntimeError("通知已送达，移交回执尚未返回")

        with (
            self._config(notify=True),
            patch.object(notification_policy, "notification_level", return_value="standard"),
            patch.multiple(
                notification_center, notification_target_chat_id=Mock(return_value="100"),
                send_event_result=sender, _dispatch_stop=Event(),
                wake_telegram_notification_dispatcher=Mock(),
            ),
        ):
            for day in (3, 4):
                self.clock.value = datetime(2026, 8, day, 12, 0, 0)
                self.assertEqual(scheduler.run_once(), 1)
                self.assertEqual(scheduler.dispatch_notification_once(), 1)
            self.clock.value = datetime(2026, 8, 5, 12, 0, 0)
            self.assertEqual(scheduler.run_once(), 1)
            with patch.object(
                notification_center, "publish_notification_event", side_effect=publish_then_lose_ack,
            ):
                self.assertEqual(scheduler.dispatch_notification_once(), 1)
            self.assertEqual(agent_library_patrol_repo.list_agent_library_patrol_notifications()[-1]["status"], "retry_wait")
            self.clock.value += timedelta(minutes=1)
            self.assertEqual(scheduler.dispatch_notification_once(), 1)
        notifications = agent_library_patrol_repo.list_agent_library_patrol_notifications()
        self.assertEqual([row["result_revision"] for row in notifications], [1, 2, 3])
        self.assertEqual([row["status"] for row in notifications], ["sent"] * 3)
        self.assertEqual([call.args[0].title for call in sender.call_args_list], [
            "Agent 全库缺集巡检发现更新",
            "Agent 全库缺集巡检已恢复正常",
            "Agent 全库缺集巡检发现更新",
        ])
        get_agent_library_patrol_result_6 = agent_library_patrol_repo.get_agent_library_patrol()
        assert get_agent_library_patrol_result_6 is not None
        self.assertEqual(get_agent_library_patrol_result_6["result_revision"], 3)

    def test_essential_recovery_is_discarded_before_standard_level_recurrence(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(side_effect=_recurring_patrol_results()), clock=self.clock,
        )
        sender = Mock(return_value=TelegramSendResult(True, message_id=100))
        level = "essential"
        with (
            self._config(notify=True),
            patch.object(notification_policy, "notification_level", side_effect=lambda: level),
            patch.multiple(
                notification_center, notification_target_chat_id=Mock(return_value="100"),
                send_event_result=sender, _dispatch_stop=Event(),
                wake_telegram_notification_dispatcher=Mock(),
            ),
        ):
            for day in (3, 4, 5):
                self.clock.value = datetime(2026, 8, day, 12, 0, 0)
                if day == 5:
                    level = "standard"
                self.assertEqual(scheduler.run_once(), 1)
                while scheduler.dispatch_notification_once():
                    pass

        rows = agent_library_patrol_repo.list_agent_library_patrol_notifications()
        self.assertEqual([(row["status"], row["attempts"]) for row in rows], [
            ("sent", 0), ("discarded", 0), ("sent", 0),
        ])
        self.assertEqual([call.args[0].title for call in sender.call_args_list], [
            "Agent 全库缺集巡检发现更新",
            "Agent 全库缺集巡检发现更新",
        ])

    def test_center_policy_suppression_discards_an_accepted_event(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)),
            notification_sender=Mock(return_value=notification_center.NotificationPublishResult(
                True, status="suppressed",
            )),
            clock=self.clock,
        )
        with self._config(notify=True):
            scheduler.run_once()
            self.assertEqual(scheduler.dispatch_notification_once(), 1)
        row, = agent_library_patrol_repo.list_agent_library_patrol_notifications()
        self.assertEqual((row["status"], row["attempts"]), ("discarded", 0))

    def test_delivery_success_marks_outbox_sent(self):
        sender = Mock(return_value=True)
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)),
            notification_sender=sender,
            clock=self.clock,
        )
        with self._config(notify=True):
            scheduler.run_once()
            self.assertEqual(scheduler.dispatch_notification_once(), 1)
        sender.assert_called_once()
        notification = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(notification["status"], "sent")
        self.assertEqual(notification["sent_at"], "2026-08-03 12:00:00")
        self.assertEqual(notification["payload_json"], "")

    def test_delivery_failure_retries_without_rolling_back_patrol_result(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)),
            notification_sender=Mock(return_value=TelegramSendResult(
                False, status_code=429, retry_after_seconds=75,
            )),
            clock=self.clock,
        )
        with self._config(notify=True):
            scheduler.run_once()
            self.assertEqual(scheduler.dispatch_notification_once(), 1)
        patrol = agent_library_patrol_repo.get_agent_library_patrol()
        notification = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        assert patrol is not None
        self.assertEqual(patrol["outcome"], "updates_available")
        self.assertEqual(notification["status"], "retry_wait")
        self.assertEqual(notification["attempts"], 1)
        self.assertEqual(notification["next_attempt_at"], "2026-08-03 12:01:15")
        self.assertEqual(notification["last_error_type"], "DeliveryFailed")

    def test_delivery_outcome_unknown_is_discarded_without_duplicate_retry(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)),
            notification_sender=Mock(
                return_value=TelegramSendResult(
                    ok=False, error="timeout", status_code=0
                )
            ),
            clock=self.clock,
        )
        with self._config(notify=True):
            scheduler.run_once()
            self.assertEqual(scheduler.dispatch_notification_once(), 1)
        notification = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(notification["status"], "discarded")
        self.assertEqual(notification["attempts"], 0)
        self.assertEqual(notification["payload_json"], "")
        self.assertEqual(notification["last_error_type"], "DeliveryOutcomeUnknown")

    def test_notification_disable_discards_backlog(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)), clock=self.clock
        )
        with self._config(notify=True):
            scheduler.run_once()
        with self._config(notify=False):
            scheduler.reload()
        notification = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(notification["status"], "discarded")
        self.assertEqual(notification["payload_json"], "")

    def test_patrol_changes_after_handoff_stop_telegram_retries(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(side_effect=_recurring_patrol_results()), clock=self.clock,
        )
        sender = Mock(return_value=TelegramSendResult(False, status_code=429))
        destination = Mock(return_value="100")
        with (
            self._config(notify=True),
            patch.object(notification_policy, "notification_level", return_value="standard"),
            patch.multiple(
                notification_center, notification_target_chat_id=destination,
                send_event_result=sender, _dispatch_stop=Event(),
                wake_telegram_notification_dispatcher=Mock(),
            ),
        ):
            for day, change in enumerate(("notify", "chat", "unchanged"), 3):
                with self.subTest(change=change):
                    self.clock.value = datetime(2026, 8, day, 12, 0, 0)
                    sender.reset_mock()
                    destination.return_value = "100"
                    sender.return_value = TelegramSendResult(False, status_code=429)
                    self.assertEqual(scheduler.run_once(), 1)
                    self.assertEqual(scheduler.dispatch_notification_once(), 1)
                    sender.assert_called_once()
                    with db.get_conn() as conn:
                        retry = conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01 00:00:00' WHERE status='retry_wait'")
                        self.assertEqual(retry.rowcount, 1)
                    destination.return_value = "200" if change == "chat" else "100"
                    sender.return_value = TelegramSendResult(True, message_id=42)
                    with self._config(notify=change != "notify"):
                        scheduler.reload()
                        notification_center.drain_telegram_notifications()
                    self.assertEqual(sender.call_count, 2 if change == "unchanged" else 1)
            with db.get_conn() as conn:
                rows = conn.execute("SELECT status FROM telegram_notification_outbox ORDER BY id")
                self.assertEqual([row[0] for row in rows], ["suppressed", "suppressed", "sent"])

    def test_notification_disabled_after_claim_does_not_start_sender(self):
        sender = Mock(return_value=True)
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)),
            notification_sender=sender,
            clock=self.clock,
        )
        with self._config(notify=True):
            scheduler.run_once()
        notification_enabled = True
        original_claim = agent_library_patrol_repo.claim_due_agent_library_patrol_notification

        def get_bool(key: str, default: bool | None = None) -> bool:
            if key == "AGENT_LIBRARY_PATROL_NOTIFY_ENABLED":
                return notification_enabled
            if key == "AGENT_LIBRARY_PATROL_ENABLED":
                return True
            return DEFAULT_BOOL_CONFIG_VALUES.get(key, False) if default is None else default

        def claim_then_disable(**kwargs):
            nonlocal notification_enabled
            item = original_claim(**kwargs)
            notification_enabled = False
            return item

        with (
            patch.multiple(
                "app.modules.agent_library_patrol_scheduler.config", get_bool=get_bool
            ),
            patch(
                "app.repositories.agent_library_patrol.claim_due_agent_library_patrol_notification",
                side_effect=claim_then_disable,
            ),
        ):
            self.assertEqual(scheduler.dispatch_notification_once(), 0)
        sender.assert_not_called()
        notification = agent_library_patrol_repo.list_agent_library_patrol_notifications()[0]
        self.assertEqual(notification["status"], "discarded")
        self.assertEqual(notification["payload_json"], "")

    def test_inconclusive_result_retries_without_claiming_complete(self):
        result = _patrol_result(status="inconclusive", ok=False)
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(result, 20)), clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["outcome"], "inconclusive")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["next_run_at"], "2026-08-03 12:15:00")

    def test_retry_budget_returns_to_normal_interval(self):
        result = _patrol_result(status="inconclusive", ok=False)
        executor = Mock(return_value=(result, 20))
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config(hours=24):
            self.assertEqual(scheduler.run_once(), 1)
            self.clock.value = datetime(2026, 8, 3, 12, 15, 0)
            self.assertEqual(scheduler.run_once(), 1)
            self.clock.value = datetime(2026, 8, 3, 13, 15, 0)
            self.assertEqual(scheduler.run_once(), 1)
        row = agent_library_patrol_repo.get_agent_library_patrol()
        self.assertEqual(executor.call_count, 3)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["next_run_at"], "2026-08-04 13:15:00")

    def test_retry_budget_survives_continuations_and_scheduler_restarts(self):
        first = _patrol_result(status="inconclusive")
        first.data.update(continuation_pending=True, last_processed_tmdb_id="12345")
        last = _patrol_result(status="inconclusive", ok=False)
        last.data.update(inconclusive_count=1, findings=[], last_processed_tmdb_id="67890")
        executor = Mock(side_effect=[(first, 20), (last, 20)] * 3)
        with self._config(hours=24):
            for attempt, delay in enumerate((15, 60, 1440)):
                for partial in (True, False):
                    scheduler = AgentLibraryPatrolScheduler(audit_executor=executor, clock=self.clock)
                    self.assertEqual(scheduler.run_once(), 1)
                    state = agent_library_patrol_repo.get_agent_library_patrol()
                    assert state is not None
                    if partial:
                        self.assertEqual(state["cycle_cursor_tmdb_id"], "12345")
                        self.assertEqual(state["attempts"], attempt)
                self.clock.value += timedelta(minutes=delay)
                self.assertEqual(datetime.fromisoformat(state["next_run_at"]), self.clock.value)
                self.assertEqual(state["attempts"], (attempt + 1) % 3)

    def test_disable_after_claim_releases_lease_without_executing(self):
        executor = Mock(return_value=(_patrol_result(), 10))
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with patch.object(scheduler, "_enabled", side_effect=(True, False)):
            self.assertEqual(scheduler.run_once(), 0)
        executor.assert_not_called()
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["lease_generation"], 2)
        self.assertEqual(row["outcome"], "")

    def test_reload_while_disabled_invalidates_active_lease(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-03 12:00:00")
        job = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time="2026-08-03 12:00:00")
        scheduler = AgentLibraryPatrolScheduler(clock=self.clock)
        with patch.object(scheduler, "_enabled", return_value=False):
            scheduler.reload()
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "pending")
        assert job is not None
        self.assertEqual(row["lease_generation"], job["lease_generation"] + 1)
        self.assertEqual(row["next_run_at"], "2026-08-03 12:00:00")

    def test_exception_after_continuation_preserves_cursor_for_retry(self):
        first = _patrol_result(status="inconclusive", ok=True)
        first.data.update(
            {
                "checked_series_count": 2,
                "continuation_pending": True,
                "last_processed_tmdb_id": "12345",
            }
        )
        executor = Mock(side_effect=[(first, 30000), RuntimeError("temporary")])
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=executor, clock=self.clock
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
            self.assertEqual(scheduler.run_once(), 1)
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["cycle_cursor_tmdb_id"], "12345")
        self.assertEqual(
            json.loads(row["cycle_accumulator_json"])["checked_series_count"], 2
        )

        run_id = row["cycle_run_id"]
        self.assertEqual(patrol_status(run_id)["status"], "queued")
        with self._config(hours=24):
            # 重启后按原断点重试两次，随后应结束旧任务，下一周期从头开始。
            fail = Mock(side_effect=RuntimeError("still unavailable"))
            for minutes in (15, 60):
                self.clock.value += timedelta(minutes=minutes)
                worker = AgentLibraryPatrolScheduler(audit_executor=fail, clock=self.clock)
                self.assertEqual(worker.run_once(), 1)
                self.assertEqual(fail.call_args.args[0]["after_tmdb_id"], "12345")
            row = agent_library_patrol_repo.get_agent_library_patrol()
            assert row is not None
            self.assertIsNone(row["cycle_run_id"])
            self.assertEqual(row["cycle_cursor_tmdb_id"], "")
            self.assertEqual(row["status"], "pending")
            old = patrol_status(run_id)
            self.assertEqual(old["status"], "failed")
            self.assertEqual(old["data"]["checked_series_count"], 2)
            self.assertEqual(old["data"]["as_of"], "2026-08-03")
            self.assertFalse(agent_library_patrol_repo.list_agent_library_patrol_notifications())
            self.clock.value += timedelta(days=1)
            fresh = _patrol_result()
            fresh.data["as_of"] = "2026-08-04"
            check = Mock(return_value=(fresh, 10))
            self.assertEqual(AgentLibraryPatrolScheduler(audit_executor=check, clock=self.clock).run_once(), 1)
            check.assert_called_once_with({"as_of": "2026-08-04", "max_series": 50})
            self.assertEqual(patrol_status(run_id)["status"], "failed")

    def test_unavailable_batch_resumes_same_run_and_finishes_at_return_time(self):
        first = _patrol_result(status="inconclusive")
        first.data.update(checked_series_count=2, continuation_pending=True, last_processed_tmdb_id="12345")
        offline = EpisodeAuditResult(False, "unavailable", "暂不可用")
        executor = Mock(side_effect=[(first, 10), (offline, 10)])
        scheduler = AgentLibraryPatrolScheduler(audit_executor=executor, clock=self.clock)
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
            started = agent_library_patrol_repo.get_agent_library_patrol()
            assert started is not None
            run_id = started["cycle_run_id"]
            self.assertEqual(scheduler.run_once(), 1)
            self.assertEqual(patrol_status(run_id)["status"], "queued")
            self.clock.value += timedelta(minutes=15)

            def recovered(arguments):
                self.clock.value += timedelta(seconds=17)
                tail = _patrol_result(status="up_to_date")
                tail.data.update(checked_series_count=1, updates_available_count=0, missing_episode_count=0, findings=[])
                return tail, 17000

            resumed = Mock(side_effect=recovered)
            self.assertEqual(AgentLibraryPatrolScheduler(audit_executor=resumed, clock=self.clock).run_once(), 1)
            self.assertEqual(resumed.call_args.args[0]["after_tmdb_id"], "12345")
            receipt = patrol_status(run_id)["data"]
            self.assertEqual(receipt["checked_series_count"], 3)
            self.assertEqual(receipt["missing_episode_count"], 2)
            self.assertEqual(receipt["last_finished_at"], "2026-08-03T12:15:17")

    def test_exception_stores_only_exception_type(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(
                side_effect=RuntimeError("token=SECRET /volume/private")
            ),
            clock=self.clock,
        )
        with self._config():
            self.assertEqual(scheduler.run_once(), 1)
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["error_type"], "RuntimeError")
        serialized = repr(dict(row))
        self.assertNotIn("SECRET", serialized)
        self.assertNotIn("/volume", serialized)

    def test_status_tool_returns_queryable_snapshot_without_triggering_download(self):
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(_patrol_result(), 10)), clock=self.clock
        )
        with self._config():
            scheduler.run_once()
        with patch(
            "app.modules.library_patrol.config.get_bool", return_value=True
        ):
            result = patrol_status()
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "updates_available")
        self.assertEqual(result["data"]["missing_episode_count"], 2)
        self.assertIn("最近一次自动缺集巡检", result["summary"])
        self.assertEqual(
            result["data"]["findings"][0]["missing_sample"][0], {"season": 2, "episode": 3}
        )
        self.assertIn("不会自动下载", " ".join(result["suggestions"]))

    def test_projection_rejects_uncontrolled_status_and_sensitive_title(self):
        result = _patrol_result(status="token=SECRET", ok=False)
        result.data["findings"][0]["title"] = "/mnt/private/api_key=SECRET"
        scheduler = AgentLibraryPatrolScheduler(
            audit_executor=Mock(return_value=(result, 10)), clock=self.clock
        )
        with self._config():
            scheduler.run_once()
        row = agent_library_patrol_repo.get_agent_library_patrol()
        assert row is not None
        projection = json.loads(row["projection_json"])
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(projection["patrol_status"], "inconclusive")
        self.assertEqual(projection["options"], [])
        self.assertNotIn("SECRET", repr(dict(row)))
        self.assertNotIn("/mnt/", repr(dict(row)))

    def test_tampered_projection_fails_closed(self):
        agent_library_patrol_repo.ensure_agent_library_patrol(next_run_at="2026-08-04 12:00:00")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE agent_library_patrol SET outcome='updates_available',projection_json=?,last_finished_at=? WHERE patrol_key='default'",
                (
                    json.dumps({"title": "https://private.invalid?token=SECRET"}),
                    "2026-08-03 12:00:00",
                ),
            )
        with patch(
            "app.modules.library_patrol.config.get_bool", return_value=True
        ):
            result = patrol_status()
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["data"]["outcome"], "inconclusive")
        self.assertEqual(result["data"]["findings"], [])
        self.assertEqual(result["data"]["checked_series_count"], 0)
        self.assertIn("覆盖不完整", result["summary"])
        self.assertNotIn("SECRET", repr(result))


class AgentLibraryPatrolCycleIdentityTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_patrol_notice")
            conn.execute("DELETE FROM agent_library_patrol_notification_outbox")
            conn.execute("DELETE FROM agent_library_patrol")
            conn.execute("DELETE FROM task_runs WHERE task_name='agent_library_patrol'")

    def test_trigger_reserves_one_identity_for_queued_and_running_cycle(self):
        current = "2026-08-03 12:00:00"
        first = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        second = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["status"], "queued")
        job = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=current)
        assert job is not None
        self.assertEqual(job["cycle_run_id"], first["run_id"])
        reused = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        self.assertEqual(reused["status"], "already_running")
        self.assertEqual(reused["run_id"], first["run_id"])

    def test_cycle_survives_batches_restart_and_rejects_old_lease_terminal(self):
        from app.modules.library_patrol import build_persisted_patrol_projection
        current = "2026-08-03 12:00:00"
        first = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        initial = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=current)
        assert initial is not None
        raw = json.dumps(build_persisted_patrol_projection(asdict(_patrol_result())))
        self.assertTrue(agent_library_patrol_repo.continue_agent_library_patrol(
            expected_lease_generation=int(initial["lease_generation"]), next_run_at=current,
            cycle_as_of="2026-08-03", cycle_cursor_tmdb_id="12345", cycle_accumulator_json=raw,
        ))
        second = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=current)
        assert second is not None
        self.assertEqual(second["cycle_run_id"], first["run_id"])
        db.init_db()
        recovered = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=db.now())
        assert recovered is not None
        self.assertEqual(recovered["cycle_run_id"], first["run_id"])
        self.assertFalse(agent_library_patrol_repo.update_agent_library_patrol(
            status="pending", outcome="failed", attempts=0, next_run_at=current,
            expected_lease_generation=int(initial["lease_generation"]), projection_json=raw,
        ))
        run = db.get_task_run(int(first["run_id"]))
        assert run is not None
        self.assertEqual(run["status"], "running")
        self.assertTrue(agent_library_patrol_repo.update_agent_library_patrol(
            status="pending", outcome="up_to_date", attempts=0, next_run_at=current,
            expected_lease_generation=int(recovered["lease_generation"]), projection_json=raw,
        ))
        run = db.get_task_run(int(first["run_id"]))
        assert run is not None
        self.assertEqual(run["status"], "up_to_date")
        next_cycle = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        self.assertNotEqual(next_cycle["run_id"], first["run_id"])

    def test_cancel_queued_cycle_closes_exact_run_before_reusing_singleton(self):
        current = "2026-08-03 12:00:00"
        first = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        self.assertTrue(agent_library_patrol_repo.cancel_agent_library_patrol_lease(next_run_at=current))
        run = db.get_task_run(int(first["run_id"]))
        assert run is not None
        self.assertEqual(run["status"], "cancelled")
        next_cycle = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        self.assertNotEqual(next_cycle["run_id"], first["run_id"])

    def test_notification_failure_rolls_back_cycle_and_task_terminal_together(self):
        import sqlite3
        current = "2026-08-03 12:00:00"
        admitted = agent_library_patrol_repo.trigger_agent_library_patrol(next_run_at=current)
        job = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=current)
        assert job is not None
        with db.get_conn() as conn:
            conn.execute("CREATE TRIGGER fail_patrol_notice BEFORE INSERT ON agent_library_patrol_notification_outbox BEGIN SELECT RAISE(ABORT,'notice unavailable'); END")
        def remove_fault():
            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER IF EXISTS fail_patrol_notice")
        self.addCleanup(remove_fault)
        with self.assertRaises(sqlite3.IntegrityError):
            agent_library_patrol_repo.update_agent_library_patrol(
                status="pending", outcome="updates_available", attempts=0, next_run_at=current,
                expected_lease_generation=int(job["lease_generation"]),
                result_fingerprint="a" * 64, notification_payload_json="{}", enqueue_notification=True,
            )
        row = agent_library_patrol_repo.get_agent_library_patrol()
        run = db.get_task_run(int(admitted["run_id"]))
        assert row is not None and run is not None
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["cycle_run_id"], admitted["run_id"])
        self.assertEqual(run["status"], "running")
        self.assertEqual(agent_library_patrol_repo.list_agent_library_patrol_notifications(), [])
