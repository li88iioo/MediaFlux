"""批量自动归档是单独保存、默认关闭的业务授权。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import JSONResponse
from starlette.requests import Request

from app import config
from app.routes.api import get_config, save_config
from tests.support import authenticated_session, isolated_test_database


KEY = "AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"
PARENT = "AGENT_RECOGNITION_REVIEW_ENABLED"
ROOT = Path(__file__).resolve().parents[1]


class BatchAutoReviewSettingsTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.env_file = Path(directory) / "user.env"
        self.stack.enter_context(patch.dict(os.environ, {
            "ENV_WEB_PASSPORT": "batch-review-admin", "ENV_WEB_PASSWORD": "batch-review-test",
            "WEB_SECRET_KEY": "batch-review-test-secret",
        }, clear=True))
        self.stack.enter_context(patch.object(config, "ENV_FILE", self.env_file))
        self.stack.enter_context(patch.object(config, "_cache", None))
        self.stack.enter_context(patch.object(config, "_STARTUP_ENV_OVERRIDES", frozenset()))
        self.stack.enter_context(patch("app.modules.backup.config_snapshot_guard", side_effect=lambda _paths: nullcontext()))
        self.stack.enter_context(patch("app.services.clear_dashboard_cache"))
        self.stack.enter_context(patch("app.agent.feature_gate.invalidate_agent_runtime_generation"))
        self.wake = self.stack.enter_context(patch("app.modules.organize_confirmations.wake_recognition_review_dispatcher"))
        config.write_env_file(self.env_file, {}, replace=False)
        self.stack.enter_context(isolated_test_database())
        from app.agent.feature_gate import initialize_runtime_fence
        initialize_runtime_fence()
        self.request = Request({"type": "http", "session": authenticated_session(), "app": SimpleNamespace(
            state=SimpleNamespace(background_services_enabled=False, media_proxy_manager=None),
        )})

    def test_existing_review_permission_does_not_grant_batch_writes(self):
        self.assertEqual(save_config(self.request, {PARENT: True}), {"success": True})
        self.assertEqual(get_config(self.request)[KEY], "0")
        self.assertFalse(config.get_bool(KEY))
        self.assertNotIn(KEY, config.read_env_snapshot(self.env_file)[1])

    def test_explicit_choice_is_persisted_before_dispatcher_wakes(self):
        observed = []
        self.wake.side_effect = lambda: observed.append(config.get_bool(KEY))
        for raw, expected in ((True, "1"), ("off", "0")):
            with self.subTest(value=raw):
                self.assertEqual(save_config(self.request, {KEY: raw}), {"success": True})
                self.assertEqual(get_config(self.request)[KEY], expected)
                self.assertEqual(config.read_env_snapshot(self.env_file)[1][KEY], expected)
        self.assertEqual(observed, [True, False])
        # 授权子项不暗中打开模型、主动复核或 NSFW 权限。
        self.assertEqual(config.read_env_snapshot(self.env_file)[1], {KEY: "0"})

    def test_invalid_value_cannot_change_permission_or_restart_review(self):
        before = self.env_file.read_bytes()
        for invalid in ("", "enabled", "2", None, [], {}):
            with self.subTest(value=invalid):
                response = save_config(self.request, {KEY: invalid})
                assert isinstance(response, JSONResponse)
                self.assertEqual(response.status_code, 400)
                self.assertIn(KEY, json.loads(bytes(response.body))["error"])
                self.assertEqual(self.env_file.read_bytes(), before)
        self.wake.assert_not_called()

    def test_environment_managed_permission_cannot_be_overridden(self):
        config.set_and_save({KEY: "0"})
        with patch.dict(os.environ, {KEY: "1"}), patch.object(config, "_STARTUP_ENV_OVERRIDES", frozenset({KEY})):
            self.assertIn(KEY, get_config(self.request)["__managed_fields"])
            response = save_config(self.request, {KEY: "0"})
        assert isinstance(response, JSONResponse)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(config.read_env_snapshot(self.env_file)[1][KEY], "0")
        self.wake.assert_not_called()

    def test_setting_explains_scope_and_readonly_behavior(self):
        html = (ROOT / "app/templates/settings.html").read_text()
        option = html.split('class="metadata-option metadata-batch-auto-review"', 1)[1].split("</div>", 1)[0]
        for text in ("普通光鸭 TMDB", "无冲突", "手动只读复核保持只读", "默认关闭", "NSFW 和本地媒体"):
            self.assertIn(text, option)
        self.assertIn(f'data-requires="{PARENT}"', option)
        self.assertIn('aria-describedby="batchAutoReviewDescription batchAutoReviewDependency"', option)
        self.assertEqual(html.count(f'data-key="{KEY}"'), 1)
