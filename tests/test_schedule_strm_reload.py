"""STRM 的配置热更新应保留未改变的到期时点。"""

from datetime import datetime
from unittest.mock import patch

import pytest

from app import config
from app.modules import schedule_policy
from app.modules import scheduler as strm
from tests.support import initialized_web_runtime


@pytest.mark.parametrize(
    ("change", "runs"),
    [({"notify_enabled": False}, 1), ({"enabled": False}, 0), ({"cron": "0 5 * * *"}, 0)],
)
def test_policy_save_at_due_time_only_replaces_a_changed_schedule(change, runs):
    with (
        initialized_web_runtime(),
        patch.object(strm, "datetime", wraps=datetime) as clock,
        patch.object(strm, "get_scheduler") as get_scheduler,
    ):
        config.set_and_save({
            "STRM_SCHEDULE_ENABLED": "1", "STRM_SCHEDULE_CRON": "0 4 * * *",
            "STRM_NOTIFY_ENABLED": "1",
        })
        scheduler = strm.STRMScheduler()
        get_scheduler.return_value = scheduler
        with (
            patch.object(scheduler, "validate_config", return_value=""),
            patch.object(scheduler, "trigger", return_value={"ok": True}) as trigger,
        ):
            clock.now.return_value = datetime(2026, 12, 19, 3, 59, 58)
            scheduler._tick()
            trigger.assert_not_called()
            _, fingerprint = schedule_policy.prepare_policy_change("strm", change)

            clock.now.return_value = datetime(2026, 12, 19, 4, 0, 2)
            saved = schedule_policy.apply_policy_change("strm", change, expected_fingerprint=fingerprint)
            assert saved["ok"] and saved["data"]["runtime_refreshed"]
            trigger.assert_not_called()
            scheduler._tick()
            scheduler._tick()
            assert trigger.call_count == runs
            if runs:
                trigger.assert_called_once_with("cron")
