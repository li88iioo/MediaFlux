"""普通 TMDB 批量自动复核只授权新归档；实际执行器 + 隔离数据库/云盘。"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from app import database as db
from app.modules import organize_confirmations as confirmations
from app.modules.agent_recognition_review import RecognitionReviewDecision
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
from app.repositories import organize_confirmations as repo
from tests import test_episode_research_confirmation as fixtures
from tests.support import IsolatedDatabaseTestCase
from tests.test_guangya_directory_scrape import _file


class BatchAutoReviewTests(IsolatedDatabaseTestCase):
    @contextmanager
    def build(self):
        case = fixtures.EpisodeResearchConfirmationTests()
        try:
            case.setUp()
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "1"
            case.enterContext(patch.object(confirmations, "get", side_effect=lambda k, default="": case.values.get(k, default)))
            case.enterContext(patch.object(confirmations, "_notify_recognition_review"))
            case.payload.update(_confirmation_batch="batch", _batch_auto_confirm=True, review_only=False)
            # 普通季内编号，无 episode-research 收据；检验新批次走原整理器。
            for number, item in enumerate(case.payload["files"], 1):
                name = f"Fixture.Show.S01E{number:02d}.NF.WEB-DL.mkv"
                case.cloud.rename(item["file_id"], name)
                item.update(name=name, episode=number)
            yield case
        finally:
            case.doCleanups()

    @staticmethod
    def approved():
        return RecognitionReviewDecision(status="approved", candidate_index=0, confidence=.99,
                                         reason_code="evidence_consistent", summary="已核对作品及季集")

    def test_only_new_ordinary_tmdb_batches_inherit_explicit_automatic_setting(self):
        with self.build() as case:
            group = copy.deepcopy(case.payload)
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
            old_actions = confirmations.create_confirmation_actions(group, case.rules, chat_id="owner-chat", review_ready=True)
            old_token = old_actions[0].callback_data.split(":")[1]
            self.assertIs(confirmations.decode_row(repo.get_organize_confirmation(old_token))["review_only"], True)
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "1"
            self.assertNotIn("_batch_auto_confirm", confirmations.decode_row(repo.get_organize_confirmation(old_token)))
            group["identity"] = "第二组"
            actions = confirmations.create_confirmation_actions(group, case.rules, chat_id="owner-chat", review_ready=True)
            token = actions[0].callback_data.split(":")[1]
            payload = confirmations.decode_row(repo.get_organize_confirmation(token))
            self.assertIs(payload["_batch_auto_confirm"], True)
            self.assertIs(payload["review_only"], False)
            # 既有只读任务不会因为开关变化转自动；新主动请求也总是只读。
            repo.request_organize_confirmation_reviews([token], chat_id="owner-chat")
            self.assertIs(confirmations.decode_row(repo.get_organize_confirmation(token))["review_only"], True)

    def test_adult_or_mixed_provider_batches_are_never_in_scope(self):
        with self.build() as case:
            for kind in ("nsfw", "clean_title", "metatube", "local", "unknown_source"):
                with self.subTest(kind=kind):
                    payload = copy.deepcopy(case.payload)
                    if kind == "nsfw": payload["rules"]["nsfw_exclusive"] = True
                    elif kind in {"clean_title", "metatube"}:
                        payload["candidates"].append({"provider": kind, "external_id": "ABP-123", "media_type": "movie"})
                    elif kind == "local": payload["kind"] = "local_media"
                    else: payload["source_dir_id"] = ""
                    self.assertFalse(confirmations._ordinary_tmdb_batch(payload))
                    with self.assertRaises(DirectoryScrapeConflictError):
                        confirmations._validate_agent_batch_authorization(payload)

    def test_automatic_setting_uses_canonical_boolean_values(self):
        with self.build() as case:
            for value, expected in (("true", True), ("yes", True), ("1", True), ("false", False), ("0", False)):
                with self.subTest(value=value):
                    case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = value
                    self.assertIs(confirmations._batch_auto_confirmation_enabled(), expected)

    def test_success_uses_real_executor_without_deleting_or_recording_human_truth(self):
        with self.build() as case:
            self.assertEqual(case.create(self.approved()), "approved")
            with patch.object(confirmations, "_record_confirmation_learning") as learning:
                result = case.execute()
            self.assertEqual(result["stats"]["moved"], 4)
            learning.assert_not_called()
            self.assertEqual(case.cloud.deleted, [])
            for number, item in enumerate(case.payload["files"], 1):
                archived = case.cloud.infos[item["file_id"]]
                self.assertNotEqual(archived.parent_id, "source")
                self.assertIn(f"S01E{number:02d}", archived.name)

    def test_disabled_during_review_saves_suggestion_without_claiming_execution(self):
        with self.build() as case:
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
            with patch.object(confirmations, "start_confirmation") as start:
                self.assertEqual(case.create(self.approved()), "approved")
            start.assert_not_called()
            row = repo.get_organize_confirmation("episode-case")
            assert row is not None
            self.assertEqual(row["status"], "pending")
            self.assertIs(confirmations.decode_row(row)["review_only"], True)
            self.assertEqual(json.loads(row["review_result_json"])["automatic_block_reason"], "batch_auto_confirmation_disabled")

    def test_explicit_readonly_review_stays_readonly_with_automatic_setting_on(self):
        with self.build() as case:
            case.payload["review_only"] = True
            with patch.object(confirmations, "start_confirmation") as start:
                self.assertEqual(case.create(self.approved()), "approved")
            start.assert_not_called()
            row = repo.get_organize_confirmation("episode-case")
            assert row is not None
            self.assertEqual(row["status"], "pending")

    def test_queued_revocation_returns_a_manual_ticket_before_any_cloud_access(self):
        with self.build() as case:
            self.assertEqual(case.create(self.approved()), "approved")
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
            with patch.object(confirmations, "GuangYaClient") as cloud:
                with self.assertRaises(DirectoryScrapeConflictError):
                    case.execute()
            cloud.assert_not_called()
            with db.get_conn() as conn:
                pending = conn.execute("SELECT * FROM organize_confirmations WHERE status='pending'").fetchall()
            self.assertEqual(len(pending), 1)
            payload = confirmations.decode_row(pending[0])
            self.assertIs(payload["review_only"], True)
            self.assertNotIn("_batch_auto_confirm", payload)
            self.assertEqual(pending[0]["review_status"], "")
            self.assertEqual(case.cloud.deleted, [])

    def test_revocation_between_files_stops_remaining_writes_without_replaying_success(self):
        with self.build() as case:
            self.assertEqual(case.create(self.approved()), "approved")
            first_id = case.payload["files"][0]["file_id"]
            original = case.cloud.rename

            def rename_then_revoke(file_id, new_name):
                result = original(file_id, new_name)
                if file_id == first_id:
                    case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
                return result

            with patch.object(case.cloud, "rename", side_effect=rename_then_revoke):
                result = case.execute()
            self.assertEqual(result["stats"]["moved"], 1)
            self.assertGreater(result["stats"]["failed"], 0)
            for item in case.payload["files"][1:]:
                self.assertEqual(case.cloud.infos[item["file_id"]].parent_id, "source")
            self.assertEqual(case.cloud.deleted, [])
            with db.get_conn() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM organize_confirmations WHERE status='pending'").fetchone()[0], 0)

    def test_shared_write_boundary_blocks_replacement_or_late_companion_collision(self):
        with self.build() as case:
            boundary = confirmations._AgentBatchWriteBoundary(case.payload, client=case.cloud)
            item = case.payload["files"][0]
            plan = SimpleNamespace(file_id=item["file_id"], action="move", conflict_decision="new",
                                   original_name=item["name"], new_name="Fixture.Show.S01E01.mkv")
            boundary.bind_target_context(plan, "archive", companions=[], target_names=[plan.new_name])
            boundary(plan, "prepare")
            replacement = copy.copy(plan)
            replacement.action = "replace"
            with self.assertRaises(DirectoryScrapeConflictError):
                boundary(replacement, "commit")
            orphan = _file("foreign-subtitle", "Fixture.Show.S01E01.zh.srt", "archive", size=99)
            case.cloud.tree["archive"].append(orphan)
            case.cloud.infos[orphan.file_id] = orphan
            with self.assertRaises(DirectoryScrapeConflictError):
                boundary(plan, "commit")
            self.assertFalse(boundary.media_write_attempted)
            self.assertEqual(case.cloud.infos[item["file_id"]].parent_id, "source")
            self.assertEqual(case.cloud.deleted, [])

    def test_source_rules_change_invalidates_new_batch_automatic_writes(self):
        with self.build() as case:
            boundary = confirmations._AgentBatchWriteBoundary(case.payload, client=case.cloud)
            item = case.payload["files"][0]
            plan = SimpleNamespace(file_id=item["file_id"], action="move", conflict_decision="new",
                                   original_name=item["name"], new_name="Fixture.Show.S01E01.mkv")
            with patch.object(confirmations.OrganizeRules, "from_config", return_value=replace(case.rules, target_dir_id="changed")):
                with self.assertRaises(DirectoryScrapeConflictError):
                    boundary(plan, "prepare")
            self.assertFalse(boundary.media_write_attempted)
