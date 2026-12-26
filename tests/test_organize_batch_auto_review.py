"""普通 TMDB 批量自动复核只授权新归档；实际执行器 + 隔离数据库/云盘。"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from app import database as db
from app.modules import organize_confirmation_batches as batches
from app.modules import organize_confirmations as confirmations
from app.modules.agent_recognition_review import RecognitionReviewDecision, tmdb_competition_scope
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

    def test_batch_handoff_projects_conflict_and_all_choices_on_the_new_ticket(self):
        from app.modules import telegram_confirmation_batch as telegram_batch
        from app.modules import telegram_notification_center as notifications
        from app.modules.telegram_notification_policy import NotificationTopic

        with self.build() as case:
            batch_id = "a" * 32
            case.payload.update(_confirmation_batch=batch_id, _notification_suppressed=False,
                                allow_skip_terminal=True)
            case.payload["candidates"].append({**case.payload["candidates"][0], "tmdb_id": "200", "title": "另一候选"})
            with patch.object(notifications, "allows_notification", return_value=True), \
                    patch.object(notifications, "wake_telegram_notification_dispatcher"):
                reviewed = replace(self.approved(), identity_validation={
                    "competition_scope": tmdb_competition_scope(case.payload, 0),
                })
                self.assertEqual(case.create(reviewed), "approved")
                case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
                with self.assertRaisesRegex(DirectoryScrapeConflictError, "未授权或已关闭"):
                    case.execute()

                groups = batches.list_confirmations(batch_id=batch_id, status="all", chat_id="owner-chat")
                self.assertEqual(groups["counts"], {"pending": 1})
                item, = groups["items"]
                ticket = item["confirmation_id"]
                self.assertNotEqual(ticket, "episode-case")
                self.assertIn("未授权或已关闭", item["error"])
                self.assertEqual([candidate["index"] for candidate in item["candidates"]], [0, 1])

                self.assertTrue(telegram_batch._publish_batch_view(batch_id, chat_id="owner-chat", detail_token=ticket))
                snapshot = notifications.get_notification_thread_snapshot(
                    f"confirmation-batch:{batch_id}", topic=NotificationTopic.CONFIRMATION, chat_id="owner-chat",
                )
                assert snapshot is not None
                self.assertTrue(any("未授权或已关闭" in str(line) for line in snapshot.event.lines))
                callbacks = {action.callback_data for action in snapshot.event.actions}
                self.assertTrue({f"orgc:{ticket}:0", f"orgc:{ticket}:1", f"orgc:{ticket}:skip"} <= callbacks)

                old, = batches.list_confirmations(confirmation_ids=["episode-case"], status="all")["items"]
                self.assertEqual(old["status"], "failed")
                with self.assertRaisesRegex(ValueError, "已处理"):
                    confirmations.start_confirmation("episode-case", 0, chat_id="owner-chat", dispatch=False)
                batches.save_selection(ticket, 1, chat_id="owner-chat")
                entries = [{"confirmation_id": ticket, "candidate_index": 1}]
                preview = batches.preview_choices(entries, chat_id="owner-chat")
                self.assertEqual(batches.submit_choices(entries, preview["digest"], chat_id="owner-chat")["accepted"], 1)
                queued = repo.get_organize_confirmation(ticket)
                assert queued is not None
                self.assertEqual((queued["status"], queued["selected_index"], queued["confirmation_actor"]), ("queued", 1, "human"))

    def test_existing_batch_retry_lock_depends_on_original_execution_authority(self):
        with self.build() as case:
            for explicit in (False, True):
                with self.subTest(explicit=explicit):
                    original_token = f"legacy-{explicit}"
                    retry_token = f"retry-{explicit}"
                    payload = copy.deepcopy(case.payload)
                    payload.update(_confirmation_batch=original_token, _explicit_approval=explicit)
                    payload["candidates"].append({**payload["candidates"][0], "tmdb_id": "200"})
                    fingerprint = confirmations._fingerprint(payload)
                    repo.create_organize_confirmation(
                        token=original_token, fingerprint=fingerprint, chat_id="owner-chat",
                        source_name="Fixture Show", directory_path="Fixture Show", payload=payload,
                        expires_at="2099-01-01 00:00:00",
                    )
                    with db.get_conn() as conn:
                        conn.execute("UPDATE organize_confirmations SET status='failed',confirmation_actor='agent',"
                                     "selected_index=0,error='原冲突说明' WHERE token=?", (original_token,))
                    payload.pop("_batch_auto_confirm")
                    payload.update(review_only=True, _retry_selected_index=0)
                    repo.create_organize_confirmation(
                        token=retry_token, fingerprint=fingerprint, chat_id="owner-chat",
                        source_name="Fixture Show", directory_path="Fixture Show", payload=payload,
                        expires_at="2099-01-01 00:00:00",
                    )
                    view = batches.list_confirmations(batch_id=original_token, status="all")
                    self.assertEqual(view["counts"], {"pending": 1})
                    item, = view["items"]
                    entries = [{"confirmation_id": retry_token, "candidate_index": 1}]
                    if explicit:
                        self.assertEqual([candidate["index"] for candidate in item["candidates"]], [0])
                        with self.assertRaisesRegex(ValueError, "已绑定其他候选"):
                            batches.save_selection(retry_token, 1)
                        with self.assertRaisesRegex(ValueError, "已绑定其他候选"):
                            batches.preview_choices(entries)
                        with self.assertRaisesRegex(ValueError, "已绑定其他候选"):
                            confirmations.start_confirmation(retry_token, 1, chat_id="owner-chat", dispatch=False)
                    else:
                        self.assertEqual(item["error"], "原冲突说明")
                        self.assertEqual([candidate["index"] for candidate in item["candidates"]], [0, 1])
                        batches.save_selection(retry_token, 1)
                        preview = batches.preview_choices(entries)
                        self.assertEqual(batches.submit_choices(entries, preview["digest"])["accepted"], 1)

    def test_handoff_rolls_back_ticket_if_failure_receipt_cannot_be_enqueued(self):
        with self.build() as case:
            case.payload["_notification_suppressed"] = False
            self.assertEqual(case.create(self.approved()), "approved")
            case.values["AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"] = "0"
            enqueue = repo.telegram_notifications._enqueue_confirmation_delivery

            def fail_ticket_only(conn, **kwargs):
                if json.loads(kwargs["event_json"])["actions"]:
                    raise RuntimeError("cannot write retry receipt")
                enqueue(conn, **kwargs)

            with patch.object(repo.telegram_notifications, "_enqueue_confirmation_delivery", side_effect=fail_ticket_only), \
                    patch.object(confirmations, "_dispatch_due_confirmation_delivery"), \
                    self.assertRaises(DirectoryScrapeConflictError):
                case.execute()

            self.assertEqual(batches.list_confirmations(batch_id="batch", status="all")["counts"], {"failed": 1})
            receipt = repo.get_organize_confirmation_delivery("episode-case")
            assert receipt is not None
            self.assertFalse(json.loads(receipt["event_json"])["actions"])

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

    def test_revoking_proactive_review_in_a_single_group_only_allows_the_started_file(self):
        with self.build() as case:
            case.payload.pop("_confirmation_batch")
            case.payload.pop("_batch_auto_confirm")
            self.assertEqual(case.create(self.approved()), "approved")
            file_ids = [item["file_id"] for item in case.payload["files"]]
            move = case.cloud.move

            def move_then_revoke(ids, target):
                result = move(ids, target)
                case.values["AGENT_RECOGNITION_REVIEW_ENABLED"] = "0"
                return result

            with patch.object(case.cloud, "move", side_effect=move_then_revoke) as applied:
                stats = case.execute()["stats"]
            self.assertEqual([call.args[0] for call in applied.call_args_list], [[file_ids[0]]])
            self.assertEqual((stats["moved"], stats["renamed"]), (1, 1))
            self.assertGreater(stats["failed"], 0)
            self.assertIn("S01E01", case.cloud.infos[file_ids[0]].name)
            self.assertEqual([case.cloud.infos[key].parent_id for key in file_ids[1:]], ["source"] * (len(file_ids) - 1))
            with db.get_conn() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM organize_confirmations WHERE status='pending'").fetchone()[0], 0)

    def test_preupgrade_queued_choice_without_competition_proof_returns_to_human(self):
        with self.build() as case:
            case.payload["candidates"].append({**case.payload["candidates"][0], "tmdb_id": "200"})
            reviewed = replace(self.approved(), identity_validation={
                "competition_scope": tmdb_competition_scope(case.payload, 0),
            })
            self.assertEqual(case.create(reviewed), "approved")
            with db.get_conn() as conn:
                conn.execute("UPDATE organize_confirmations SET review_result_json='{}' WHERE token='episode-case'")
            with self.assertRaisesRegex(DirectoryScrapeConflictError, "仍有未排除"):
                case.execute()
            for item in case.payload["files"]:
                self.assertEqual(case.cloud.infos[item["file_id"]].parent_id, "source")
            self.assertEqual(case.cloud.deleted, [])
            pending, = batches.list_confirmations(batch_id="batch", status="pending")["items"]
            self.assertNotEqual(pending["confirmation_id"], "episode-case")
            self.assertEqual([candidate["index"] for candidate in pending["candidates"]], [0, 1])

    def test_revocation_blocks_a_companion_move_and_restores_the_file_transaction(self):
        with self.build() as case:
            video = case.payload["files"][0]
            subtitle_name = video["name"].removesuffix(".mkv") + ".zh.srt"
            subtitle = _file("subtitle", subtitle_name, "source", size=100, etag="subtitle-etag")
            case.cloud.infos[subtitle.file_id] = subtitle
            case.cloud.tree["source"].append(subtitle)
            case.payload["companions"] = [{
                "file_id": subtitle.file_id, "name": subtitle.name, "parent_id": "source",
                "etag": subtitle.etag, "size": subtitle.size, "video_file_id": video["file_id"],
            }]
            self.assertEqual(case.create(self.approved()), "approved")
            rename = case.cloud.rename

            def rename_then_revoke(file_id, name):
                result = rename(file_id, name)
                if file_id == video["file_id"] and name != video["name"]:
                    case.values["AGENT_RECOGNITION_REVIEW_ENABLED"] = "0"
                return result

            with (
                patch.object(case.cloud, "rename", side_effect=rename_then_revoke),
                patch.object(case.cloud, "move", wraps=case.cloud.move) as movement,
            ):
                stats = case.execute()["stats"]
            self.assertEqual((stats["moved"], stats["failed"]), (0, 1))
            self.assertTrue(movement.called)
            self.assertTrue(all(call.args[0] == [video["file_id"]] for call in movement.call_args_list))
            self.assertEqual((case.cloud.infos[video["file_id"]].parent_id,
                              case.cloud.infos[video["file_id"]].name), ("source", video["name"]))
            self.assertEqual(case.cloud.infos[subtitle.file_id].parent_id, "source")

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
