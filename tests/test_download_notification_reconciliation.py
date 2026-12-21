"""下载撤销/后端状态变化必须收口独立通知队列；不调用真实下载器或 Telegram。"""
from __future__ import annotations

import errno
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.clients.qbittorrent import TorrentTask
from app.modules import download_tracker as tracker_module
from app.modules import local_media_scheduler
from app.modules import telegram_notification_center as center
from app.modules.download_tracker import DownloadTracker
from app.modules.telegram_download_lifecycle import publish_download_lifecycle
from app.notifier import TelegramSendResult
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.repositories.download_staging import get_staging_cleanup_request, update_staging_cleanup
from app.repositories.telegram_notifications import get_notification
from tests.support import isolated_test_database


class DownloadNotificationReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        self.enterContext(patch('app.modules.telegram_notification_policy.notifications_enabled', return_value=True))
        self.enterContext(patch('app.modules.telegram_notification_policy.notification_level', return_value='standard'))
        stopped = center._dispatch_stop.is_set()
        center._dispatch_stop.clear()
        self.addCleanup(center._dispatch_stop.set if stopped else center._dispatch_stop.clear)
        self.sender = self.enterContext(patch.object(center, 'send_event_result', return_value=TelegramSendResult(ok=True, message_id=81)))
        self.editor = self.enterContext(patch.object(center, 'edit_event_result', return_value=TelegramSendResult(ok=True, message_id=81)))
        self.enterContext(patch.object(center, 'wake_telegram_notification_dispatcher'))

    def request(self, suffix='a', *, gy=''):
        request_id, _ = download_requests_repo.create_download_request('notify-reconcile-'+suffix, 'magnet', title='通知任务 '+suffix, chat_id='100')
        download_requests_repo.update_download_request(
            request_id, status='manual_review', qb_status='manual_review', qb_task_id=suffix*40,
            gy_status=gy, targets='both' if gy else 'qb',
            qb_task_missing_since='2000-01-01 00:00:00',
            notification_event_status='manual_review', notification_delivery_status='sent',
        )
        published = publish_download_lifecycle(request_id, deliver_now=False)
        self.assertTrue(published.accepted)
        get_notification_result = get_notification(published.event_key)
        assert get_notification_result is not None
        self.assertEqual(get_notification_result['status'], 'pending')
        return request_id, published.event_key

    def test_cancelled_qb_only_does_not_emit_queued_attention_after_restart(self):
        request_id, event_key = self.request()
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        db.init_db()
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_not_called()
        get_notification_result_2 = get_notification(event_key)
        assert get_notification_result_2 is not None
        self.assertEqual(get_notification_result_2['status'], 'suppressed')
        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result['status'], 'cancelled')

    def request_with_skipped_strm_receipt(self, request_key, *, chat_id=''):
        request_id, _ = download_requests_repo.create_download_request(
            request_key, 'share', title='同版本分享', chat_id=chat_id,
        )
        task_id = 'organize-' + request_key
        run_id = db.add_task_run('guangya_organize', 'download')
        receipt = {'task_id': task_id, 'stats': {'strm': {'ok': True, 'skipped': True, 'reason': '无变更'}}}
        organized_at = db.now()
        db.finish_task_run(run_id, 'success', json.dumps(receipt))
        download_requests_repo.update_download_request(
            request_id, targets='guangya', status='completed', gy_status='completed',
            organize_started=1, organize_status='completed', organize_run_id=run_id,
            organize_task_id=task_id, organize_finished_at=organized_at, strm_status='pending',
        )
        return request_id

    def test_restart_settles_skipped_strm_and_edits_existing_download_message_once(self):
        request_id = self.request_with_skipped_strm_receipt('share-same-version', chat_id='100')
        published = publish_download_lifecycle(request_id, media_refresh='未触发')
        self.assertTrue(published.accepted)
        self.assertEqual(self.sender.call_args.args[0].state, 'processing')

        db.init_db()
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row['strm_status'], row['strm_error']), ('skipped', '无变更'))
        self.assertTrue(row['strm_finished_at'])
        self.assertIsNone(row['strm_run_id'])
        DownloadTracker()._update_request(row, [], [])
        center.drain_telegram_notifications(event_key=published.event_key)
        event = self.editor.call_args.args[0]
        self.assertEqual(event.state, 'completed')
        self.assertIn('已跳过', dict(event.fields)['STRM'])
        self.assertEqual(dict(event.fields)['媒体库'], '未触发')
        db.init_db()
        self.assertNotIn(request_id, [r['id'] for r in download_requests_repo.list_active_download_requests()])
        self.sender.assert_called_once()
        self.editor.assert_called_once()

    def test_staging_retained_after_processing_card_reprojects_once_across_restart(self):
        from app.repositories.activity import timeline_snapshot

        request_id, _ = download_requests_repo.create_download_request(
            'staging-notice', 'magnet', title='隔离目录', chat_id='100',
        )
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='guangya', gy_status='completed',
            gy_isolated=1, gy_target_dir='stage', organize_status='queued',
            notification_event_status='completed', notification_delivery_status='sent',
        )
        published = publish_download_lifecycle(request_id)
        self.assertEqual(self.sender.call_args.args[0].state, 'processing')
        before = download_requests_repo.get_download_request(request_id)
        assert before is not None
        reason = '目标目录已有同名文件，暂存目录已保留'
        DownloadTracker()._retain_staging_without_organize(before, reason)
        db.init_db()
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row['notification_delivery_status'], 'pending')
        DownloadTracker()._update_request(row, [], [])
        center.drain_telegram_notifications(event_key=published.event_key)
        event = self.editor.call_args.args[0]
        self.assertIn(reason, event.footer)
        self.assertIn(('光鸭整理', '已跳过'), event.fields)
        self.assertEqual(event.state, 'attention')
        summary = timeline_snapshot('download', request_id)
        self.assertEqual((summary['status'], summary['data']['terminal']), ('attention', True))
        self.assertIn('目标目录已有同名文件,暂存目录已保留', summary['message'])
        db.init_db()
        self.assertNotIn(request_id, [r['id'] for r in download_requests_repo.list_active_download_requests()])
        self.sender.assert_called_once()
        self.editor.assert_called_once()

    def _archive_notice(self, *, deliver_now=True):
        request_id, _ = download_requests_repo.create_download_request(
            'staging-after-archive', 'magnet', title='已归档', chat_id='100',
        )
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='guangya', gy_status='completed', gy_isolated=1,
            gy_target_dir='stage', gy_staging_cleanup_status='pending',
            organize_started=1, organize_status='completed', strm_status='completed',
            notification_event_status='completed', notification_delivery_status='sent',
        )
        published = publish_download_lifecycle(request_id, deliver_now=deliver_now)
        self.assertTrue(published.accepted)
        return request_id, published

    def test_skipped_confirmation_edits_existing_request_without_a_new_notification(self):
        from app.repositories import organize_confirmations

        request_id, _ = download_requests_repo.create_download_request(
            'skip-staged', 'magnet', title='确认测试', chat_id='100',
        )
        task = {'task_id': 'task', 'sources': [{'id': 'stage', 'stats': {'need_confirm': 1, 'moved': 0}}]}
        run_id = db.add_task_run('guangya_organize', 'download', 'success', json.dumps(task))
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='guangya', gy_status='completed', gy_isolated=1,
            gy_target_dir='stage', gy_staging_cleanup_status='retained',
            gy_staging_cleanup_error=download_requests_repo.STAGING_AWAITING_CONFIRMATION,
            organize_task_id='task', organize_run_id=run_id, organize_started=1,
            organize_status='requires_manual', strm_status='skipped',
            notification_event_status='completed', notification_delivery_status='sent',
        )
        organize_confirmations.create_organize_confirmation(
            token='skip', fingerprint='skip', chat_id='100', source_name='stage', directory_path='/',
            payload={'organize_task_id': 'task', 'download_request_ids': [request_id],
                     'source_dir_id': 'stage', 'files': [{'file_id': 'video'}], 'allow_skip_terminal': True},
            organize_task_id='task', expires_at='2099-01-01 00:00:00',
        )
        published = publish_download_lifecycle(request_id)
        self.assertIn(('光鸭整理', '需要确认'), self.sender.call_args.args[0].fields)
        organize_confirmations.cancel_organize_confirmation(
            'skip', chat_id='100', resolution='skipped', enqueue_delivery=False,
        )
        db.init_db()
        DownloadTracker()._update_request(download_requests_repo.get_download_request(request_id), [], [])
        center.drain_telegram_notifications(event_key=published.event_key)
        self.editor.assert_called_once()
        event = self.editor.call_args.args[0]
        self.assertIn(('光鸭整理', '已跳过'), event.fields)
        self.assertIn('文件保留在原处', event.footer)
        self.assertEqual(event.state, 'downloaded')
        self.sender.assert_called_once()

    def test_staging_result_before_first_delivery_replaces_the_queued_card(self):
        request_id, published = self._archive_notice(deliver_now=False)
        staging = get_staging_cleanup_request(request_id)
        assert staging is not None
        self.assertTrue(update_staging_cleanup(staging, status='retained', error='仍有原始字幕'))
        db.init_db()
        center.drain_telegram_notifications(event_key=published.event_key)
        self.sender.assert_not_called()
        DownloadTracker()._update_request(download_requests_repo.get_download_request(request_id), [], [])
        center.drain_telegram_notifications(event_key=published.event_key)
        self.sender.assert_called_once()
        self.assertIn('仍有原始字幕', self.sender.call_args.args[0].footer)
        self.editor.assert_not_called()

    def _finish_during_first_delivery(self, receipt):
        request_id, published = self._archive_notice(deliver_now=False)

        def on_first_send(*args, **kwargs):
            staging = get_staging_cleanup_request(request_id)
            assert staging is not None
            self.assertTrue(update_staging_cleanup(staging, status='retained', error='仍有原始字幕'))
            DownloadTracker()._update_request(download_requests_repo.get_download_request(request_id), [], [])
            return receipt

        self.sender.side_effect = on_first_send
        center.drain_telegram_notifications(event_key=published.event_key)
        db.init_db()
        center.drain_telegram_notifications(event_key=published.event_key)
        self.sender.assert_called_once()
        return get_notification(published.event_key)

    def test_staging_result_during_first_delivery_preserves_remote_receipt(self):
        final = self._finish_during_first_delivery(TelegramSendResult(ok=True, message_id=81))
        assert final is not None
        self.assertEqual((final['status'], final['delivered_revision']), ('sent', final['revision']))
        self.editor.assert_called_once()
        self.assertEqual(self.editor.call_args.kwargs, {'chat_id': '100', 'message_id': 81})
        self.assertIn('仍有原始字幕', self.editor.call_args.args[0].footer)

    def test_staging_result_during_unknown_first_send_does_not_resend(self):
        final = self._finish_during_first_delivery(TelegramSendResult(ok=False, error='ReadTimeout', status_code=408))
        assert final is not None
        self.assertEqual((final['status'], final['message_id']), ('outcome_unknown', None))
        self.assertIn('仍有原始字幕', final['event_json'])
        self.editor.assert_not_called()

    def test_staging_refresh_cannot_take_over_recreated_queue_entry(self):
        request_id, published = self._archive_notice()
        staging = get_staging_cleanup_request(request_id)
        assert staging is not None
        self.assertTrue(update_staging_cleanup(staging, status='failed', error='收尾失败'))
        before = get_notification(published.event_key)
        assert before is not None
        before.update(id=before['id'] + 100, message_id=82)
        upsert = center.upsert_notification

        def replace_before_commit(*args, **kwargs):
            # 读取快照后同一个线程被重新创建，初始版本号相同。
            with db.get_conn() as conn:
                conn.execute('UPDATE telegram_notification_outbox SET id=?,message_id=? WHERE event_key=?',
                             (before['id'], before['message_id'], published.event_key))
            return upsert(*args, **kwargs)

        with patch.object(center, 'upsert_notification', side_effect=replace_before_commit):
            DownloadTracker()._update_request(download_requests_repo.get_download_request(request_id), [], [])
        center.drain_telegram_notifications(event_key=published.event_key)
        self.assertEqual(get_notification(published.event_key), before)
        self.sender.assert_called_once()
        self.editor.assert_not_called()

    def test_late_staging_result_only_edits_the_completed_download_after_restart(self):
        request_id, published = self._archive_notice()
        self.assertEqual(self.sender.call_args.args[0].state, 'completed')

        def settle(status, error='', *, restart=False):
            staging = get_staging_cleanup_request(request_id)
            assert staging is not None
            self.assertTrue(update_staging_cleanup(staging, status=status, error=error))
            if restart:
                db.init_db()
            row = download_requests_repo.get_download_request(request_id)
            assert row is not None
            DownloadTracker()._update_request(row, [], [])
            center.drain_telegram_notifications(event_key=published.event_key)
            self.assertTrue(self.editor.called)
            self.assertEqual(self.editor.call_args.kwargs['message_id'], 81)
            return self.editor.call_args.args[0]

        reason = '暂存目录还有字幕'
        alert = settle('retained', reason, restart=True)
        self.assertEqual(alert.state, 'attention')
        self.assertIn(reason, alert.footer)
        self.assertIn(('光鸭整理', '完成'), alert.fields)
        settle('retained', reason)
        self.editor.assert_called_once()
        staging = get_staging_cleanup_request(request_id)
        assert staging is not None
        self.assertTrue(update_staging_cleanup(staging, status='failed', checkpoint=True, error='正在回收'))
        self.assertFalse(download_requests_repo.list_active_download_requests())
        # 前一版已交给投递队列，但下载跟踪器尚未结算它的通知租约。
        self.assertTrue(download_requests_repo.request_download_notification_refresh(request_id))
        old = download_requests_repo.claim_download_request_notification(request_id)
        assert old is not None
        success = settle('completed')
        self.assertFalse(download_requests_repo.finalize_download_request_notification(
            request_id, old['token'], delivered=True,
        ))
        self.assertEqual(success.state, 'completed')
        self.assertNotIn(reason, success.footer)
        self.assertEqual(self.editor.call_count, 2)
        self.sender.assert_called_once()

    def test_failed_staging_refresh_never_starts_a_new_telegram_message(self):
        for case in ('missing', 'purged', 'rejected'):
            with self.subTest(case=case):
                request_id, _ = download_requests_repo.create_download_request(
                    'staging-' + case, 'magnet', title='隔离目录', chat_id='100',
                )
                download_requests_repo.update_download_request(
                    request_id, status='completed', targets='guangya', gy_status='completed', gy_isolated=1,
                    gy_target_dir='stage-' + case, organize_started=1, organize_status='completed',
                    notification_event_status='completed', notification_delivery_status='sent',
                )
                key = publish_download_lifecycle(request_id).event_key if case != 'missing' else ''
                staging = get_staging_cleanup_request(request_id)
                assert staging is not None
                self.assertTrue(update_staging_cleanup(staging, status='failed', error='清理结果未确认'))
                if case == 'purged':
                    with db.get_conn() as conn:
                        conn.execute('DELETE FROM telegram_notification_outbox WHERE event_key=?', (key,))
                self.editor.return_value = TelegramSendResult(ok=False, error='message to edit not found', status_code=400)
                for row in download_requests_repo.list_active_download_requests():
                    DownloadTracker()._update_request(row, [], [])
                center.drain_telegram_notifications()
                self.assertFalse(download_requests_repo.list_active_download_requests())
        self.assertEqual(self.sender.call_count, 2)
        self.editor.assert_called_once()
        self.assertEqual(self.editor.call_args.args[0].state, 'attention')

    def test_successful_staging_closeout_invalidates_older_notification_lease(self):
        request_id, _ = download_requests_repo.create_download_request(
            'staging-success', 'magnet', title='仅下载', chat_id='100',
        )
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='guangya', gy_status='completed',
            organize_status='queued', notification_event_status='completed', notification_delivery_status='pending',
        )
        claim = download_requests_repo.claim_download_request_notification(request_id, lease_seconds=60)
        assert claim
        self.assertTrue(publish_download_lifecycle(request_id).accepted)
        before = download_requests_repo.get_download_request(request_id)
        assert before is not None
        tracker = DownloadTracker()
        self.assertTrue(tracker._finish_without_organize(before, gy_staging_cleanup_status='completed'))
        download_requests_repo.finalize_download_request_notification(request_id, claim['token'], delivered=True)
        db.init_db()
        current = download_requests_repo.get_download_request(request_id)
        assert current is not None
        self.assertEqual(current['notification_delivery_status'], 'pending')
        tracker._retain_staging_without_organize(before, '过时的收尾失败')
        DownloadTracker()._update_request(current, [], [])
        event = self.editor.call_args.args[0]
        self.assertEqual(event.state, 'downloaded')
        self.assertEqual(event.title, '✅ 下载完成（自动入库已跳过）')
        self.assertNotIn('过时', event.footer)
        self.sender.assert_called_once()
        self.editor.assert_called_once()

    def test_local_import_read_failure_updates_original_message_once_across_restarts(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        incoming, library = folder / 'incoming', folder / 'library'
        release = incoming / 'Movie.Release'
        release.mkdir(parents=True)
        library.mkdir()
        video = release / 'Movie.2025.mkv'
        video.write_bytes(b'isolated media')
        source_id = local_media_repo.create_local_media_source('incoming', 'configured:qb', '/qb', str(incoming))
        local_media_repo.upsert_local_library_target(source_id, 'default', str(library))
        seed = TorrentTask(
            'a' * 40, release.name, 1.0, 'uploading', '/qb', f'/qb/{release.name}', 1, 1, 0, 0, 0, 0, '', 1,
        )
        request_id, _ = download_requests_repo.create_download_request(seed.hash, 'magnet', title=seed.name, chat_id='100')
        download_requests_repo.update_download_request(
            request_id, status='downloading', targets='qb', qb_status='downloading', qb_task_id=seed.hash,
        )
        scheduler = local_media_scheduler.LocalMediaScheduler()
        self.addCleanup(scheduler.shutdown)
        tracker = DownloadTracker()
        real_iterdir = Path.iterdir
        reads = []

        def unreadable_mount(path):
            if path == release:
                reads.append(path)
                raise OSError(errno.EIO, 'isolated mount read failure')
            return real_iterdir(path)

        def tracker_config(key, default=''):
            return 'http://qb.invalid' if key == 'QB_URL' else default

        with (
            patch.object(tracker_module, 'get', side_effect=tracker_config),
            patch.object(DownloadTracker, '_run_staging_reconciliation_if_due', return_value=0),
            patch.object(DownloadTracker, '_run_torrent_data_cleanup_if_due', return_value=0),
            patch.object(DownloadTracker, '_qb_tasks', return_value=(True, [seed])) as qb,
            patch.object(local_media_scheduler, 'get_local_media_scheduler', return_value=scheduler),
            patch.object(Path, 'iterdir', unreadable_mount),
        ):
            self.assertEqual(tracker.run_once(), 1)
            key = center.notification_thread_event_key(f'download:{request_id}', topic='download', chat_id='100')
            original = get_notification(key)
            assert original is not None
            self.assertEqual((original['status'], original['revision'], original['message_id']), ('sent', 1, 81))
            self.assertEqual(center.deserialize_notification_event(original['event_json']).state, 'processing')
            self.sender.assert_called_once()

            for _ in range(tracker_module._MAX_LOCAL_IMPORT_PROBE_ATTEMPTS - 2):
                self.assertEqual(tracker.run_once(), 1)
            self.assertEqual(get_notification(key), original)
            self.editor.assert_not_called()

            # 失败必须在进入通知发布前与恢复意图一起提交。
            with patch.object(tracker, '_notify_completion', side_effect=SystemExit), self.assertRaises(SystemExit):
                tracker.run_once()
            failed = download_requests_repo.get_download_request(request_id)
            assert failed is not None
            self.assertEqual((failed['status'], failed['qb_status'], failed['local_import_status']), ('completed', 'completed', 'failed'))
            self.assertEqual(failed['local_import_attempts'], tracker_module._MAX_LOCAL_IMPORT_PROBE_ATTEMPTS)
            self.assertEqual(failed['notification_delivery_status'], 'pending')
            self.assertTrue(download_requests_repo.can_retry_download_local_import(failed))
            self.assertEqual(get_notification(key), original)

            # 首次恢复交给 outbox，模拟编辑成功后、确认请求侧租约前再次中断。
            qb.return_value = (False, [])
            db.init_db()
            with patch.object(download_requests_repo, 'finalize_download_request_notification', side_effect=SystemExit), self.assertRaises(SystemExit):
                DownloadTracker().run_once()
            published = get_notification(key)
            assert published is not None
            self.assertEqual((published['id'], published['message_id']), (original['id'], 81))
            self.assertEqual((published['revision'], published['delivered_revision']), (2, 2))
            self.editor.assert_called_once()
            self.assertEqual(self.editor.call_args.kwargs, {'chat_id': '100', 'message_id': 81})
            event = self.editor.call_args.args[0]
            self.assertEqual(event.state, 'error')
            self.assertEqual(dict(event.fields)['本地整理'], '失败')
            self.assertIn('不可完整读取', event.footer)

            db.init_db()
            cold_tracker = DownloadTracker()
            self.assertEqual(cold_tracker.run_once(), 1)
            self.assertEqual(cold_tracker.run_once(), 0)
            self.assertTrue(center.drain_telegram_notifications(event_key=key))

        finished = get_notification(key)
        assert finished is not None
        self.assertEqual((finished['status'], finished['revision'], finished['message_id']), ('sent', 2, 81))
        self.sender.assert_called_once()
        self.editor.assert_called_once()
        self.assertEqual(len(reads), tracker_module._MAX_LOCAL_IMPORT_PROBE_ATTEMPTS)
        self.assertFalse(local_media_repo.list_local_media_tasks())
        self.assertEqual(video.read_bytes(), b'isolated media')

    def test_local_import_failure_replaces_an_old_lease_without_replaying_an_unknown_send(self):
        request_id, _ = download_requests_repo.create_download_request('unknown-import-send', 'magnet', chat_id='100')
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='qb', qb_status='completed', qb_completion_identity='original-seed',
            local_import_status='pending', notification_event_status='completed', notification_delivery_status='pending',
        )
        tracker = DownloadTracker()
        self.sender.return_value = TelegramSendResult(ok=False, error='ReadTimeout', status_code=408)
        tracker._notify_completion(download_requests_repo.get_download_request(request_id), 'completed', '', {})
        key = center.notification_thread_event_key(f'download:{request_id}', topic='download', chat_id='100')
        original = get_notification(key)
        assert original is not None
        self.assertEqual((original['status'], original['message_id']), ('outcome_unknown', None))
        self.assertEqual(center.deserialize_notification_event(original['event_json']).state, 'processing')

        self.assertTrue(download_requests_repo.request_download_notification_refresh(request_id))
        lease = download_requests_repo.claim_download_request_notification(request_id)
        assert lease is not None
        with patch.object(tracker, '_notify_completion'):
            tracker._update_request(download_requests_repo.get_download_request(request_id), [], [], gy_available=False)
        failed = download_requests_repo.get_download_request(request_id)
        assert failed is not None
        self.assertEqual((failed['local_import_status'], failed['notification_delivery_status']), ('failed', 'pending'))
        self.assertFalse(download_requests_repo.finalize_download_request_notification(request_id, lease['token'], delivered=True))

        db.init_db()
        active, = download_requests_repo.list_active_download_requests()
        DownloadTracker()._update_request(active, [], [], qb_available=False, gy_available=False)
        self.assertFalse(center.drain_telegram_notifications(event_key=key))
        current = get_notification(key)
        assert current is not None
        self.assertEqual((current['id'], current['status'], current['message_id']), (original['id'], 'outcome_unknown', None))
        self.assertEqual(center.deserialize_notification_event(current['event_json']).state, 'error')
        self.sender.assert_called_once()
        self.editor.assert_not_called()

    def _local_import_history_request(self, key, *, chat_id='100'):
        request_id, _ = download_requests_repo.create_download_request(key, 'magnet', chat_id=chat_id)
        download_requests_repo.update_download_request(
            request_id, status='completed', targets='qb', qb_status='completed', local_import_status='pending',
            notification_event_status='completed', notification_delivery_status='sent',
        )
        return request_id

    def test_restart_repairs_only_the_delivered_processing_message_in_the_original_chat(self):
        matching = self._local_import_history_request('history-matching', chat_id='')
        unknown = self._local_import_history_request('history-unknown')
        terminal = self._local_import_history_request('history-terminal')
        pending = self._local_import_history_request('history-pending')
        absent = self._local_import_history_request('history-absent')
        with patch('app.notifier._init'):
            with patch('app.notifier._chat_id', '100'):
                original = publish_download_lifecycle(matching)
                self.assertTrue(original.delivered)
            with patch('app.notifier._chat_id', '200'):
                wrong_chat = publish_download_lifecycle(matching)
                self.assertTrue(wrong_chat.delivered)
        self.sender.return_value = TelegramSendResult(ok=False, error='ReadTimeout', status_code=408)
        lost = publish_download_lifecycle(unknown)
        self.assertEqual(lost.status, 'outcome_unknown')
        self.sender.return_value = TelegramSendResult(ok=True, message_id=81)
        for request_id in (matching, unknown, terminal, absent):
            download_requests_repo.update_download_request(
                request_id, local_import_status='failed', local_import_error='历史挂载读取失败',
            )
        finished = publish_download_lifecycle(terminal)
        waiting = publish_download_lifecycle(pending)
        self.assertTrue(finished.delivered and waiting.delivered)
        untouched_requests = {i: download_requests_repo.get_download_request(i) for i in (unknown, terminal, pending, absent)}
        untouched_outbox = {notice.event_key: get_notification(notice.event_key) for notice in (wrong_chat, lost, finished, waiting)}

        db.init_db(default_notification_chat_id='100')
        db.init_db(default_notification_chat_id='200')
        active, = download_requests_repo.list_active_download_requests()
        self.assertEqual(active['id'], matching)
        self.assertEqual(active['notification_delivery_status'], 'pending')
        # 已验证的默认会话已冻结，即使配置变化仍只编辑原会话。
        with patch('app.notifier._init'), patch('app.notifier._chat_id', '200'):
            DownloadTracker()._update_request(active, [], [], qb_available=False, gy_available=False)
        self.editor.assert_called_once()
        self.assertEqual(self.editor.call_args.kwargs, {'chat_id': '100', 'message_id': 81})
        self.assertEqual(self.editor.call_args.args[0].state, 'error')
        self.assertEqual(self.sender.call_count, 5)

        db.init_db(default_notification_chat_id='200')
        self.assertFalse(download_requests_repo.list_active_download_requests())
        for request_id, previous in untouched_requests.items():
            self.assertEqual(download_requests_repo.get_download_request(request_id), previous)
        for key, previous in untouched_outbox.items():
            self.assertEqual(get_notification(key), previous)

    def test_historical_recovery_never_falls_back_to_sending_a_new_message(self):
        originals = {}
        for case in ('purged', 'rejected'):
            request_id = self._local_import_history_request('history-' + case)
            notice = publish_download_lifecycle(request_id)
            self.assertTrue(notice.delivered)
            originals[case] = notice.event_key
            download_requests_repo.update_download_request(request_id, local_import_status='failed')

        db.init_db()
        queued = download_requests_repo.list_active_download_requests()
        self.assertEqual(len(queued), 2)
        with db.get_conn() as conn:
            conn.execute('DELETE FROM telegram_notification_outbox WHERE event_key=?', (originals['purged'],))
        self.editor.return_value = TelegramSendResult(ok=False, error='message to edit not found', status_code=400)
        for row in queued:
            DownloadTracker()._update_request(row, [], [], qb_available=False, gy_available=False)
        self.editor.assert_called_once()
        self.assertEqual(self.sender.call_count, 2)
        self.assertIsNone(get_notification(originals['purged']))
        rejected = get_notification(originals['rejected'])
        assert rejected is not None
        self.assertEqual(rejected['status'], 'suppressed')
        db.init_db()
        self.assertFalse(download_requests_repo.list_active_download_requests())

    def test_restart_requeues_skipped_strm_notification_only_in_supplied_default_chat(self):
        default_chat, other_chat = '100', '200'
        matching = self.request_with_skipped_strm_receipt('legacy-share-default')
        nonmatching = self.request_with_skipped_strm_receipt('legacy-share-other')
        self.enterContext(patch('app.notifier._init'))
        old_outbox = {}
        for request_id, chat_id in ((matching, default_chat), (matching, other_chat), (nonmatching, other_chat)):
            with patch('app.notifier._chat_id', chat_id):
                published = publish_download_lifecycle(request_id)
            self.assertTrue(published.accepted)
            notification = get_notification(published.event_key)
            assert notification is not None
            self.assertEqual((notification['chat_id'], notification['status']), (chat_id, 'sent'))
            old_outbox[published.event_key] = notification

        with patch('app.config.get', side_effect=AssertionError('数据库恢复不得读取配置')) as read_config, patch(
            'app.config._ensure_loaded', side_effect=AssertionError('数据库恢复不得加载配置'),
        ) as load_config:
            db.init_db(default_notification_chat_id=default_chat)
        read_config.assert_not_called()
        load_config.assert_not_called()

        for request_id, delivery in ((matching, 'pending'), (nonmatching, '')):
            row = download_requests_repo.get_download_request(request_id)
            assert row is not None
            self.assertEqual((row['chat_id'], row['notification_payload_json']), ('', ''))
            self.assertEqual((row['strm_status'], row['notification_delivery_status']), ('skipped', delivery))

        active = download_requests_repo.list_active_download_requests()
        self.assertEqual([row['id'] for row in active], [matching])
        with patch('app.notifier._chat_id', default_chat):
            DownloadTracker()._update_request(active[0], [], [])
            center.drain_telegram_notifications()
        self.assertEqual(self.sender.call_count, len(old_outbox))
        self.editor.assert_called_once()
        self.assertEqual(self.editor.call_args.kwargs, {'chat_id': default_chat, 'message_id': 81})
        self.assertEqual(self.editor.call_args.args[0].state, 'completed')
        for event_key, notification in old_outbox.items():
            if notification['chat_id'] == other_chat:
                self.assertEqual(get_notification(event_key), notification)

    def test_old_interruption_is_repaired_only_for_its_unclaimed_skipped_run(self):
        from app.repositories.strm_request_ownership import INTERRUPTED_ERROR

        request_ids = {}
        for case in (
            'skipped', 'different_task', 'owned_work', 'new_generation', 'independent_failure',
            'started', 'manual_confirmation', 'invalid_receipt',
        ):
            request_id, _ = download_requests_repo.create_download_request(case, 'share')
            task_id = 'organize-' + case
            handoff = {'ok': True, 'skipped': True, 'reason': '未启用'} if case != 'started' else {'ok': True}
            receipt = {'task_id': task_id, 'stats': {'strm': handoff, 'need_confirm': int(case == 'manual_confirmation')}}
            run_id = db.add_task_run('guangya_organize', 'download')
            organized_at = db.now()
            db.finish_task_run(run_id, 'success', 'invalid' if case == 'invalid_receipt' else json.dumps(receipt))
            download_requests_repo.update_download_request(
                request_id, targets='guangya', status='completed', gy_status='completed',
                organize_status='completed', organize_started=1, organize_run_id=run_id, organize_finished_at=organized_at,
                organize_task_id='another-task' if case == 'different_task' else task_id,
                strm_status='failed', strm_error='独立失败' if case == 'independent_failure' else INTERRUPTED_ERROR,
            )
            if case == 'owned_work':
                with db.get_conn() as conn:
                    conn.execute(
                        "INSERT INTO strm_request_work(request_id,generation,organize_task_id,kind,work_key) "
                        "VALUES(?,0,?,'change','file')", (request_id, task_id),
                    )
            elif case == 'new_generation':
                with db.get_conn() as conn:
                    conn.execute("UPDATE download_requests SET strm_generation=1 WHERE id=?", (request_id,))
            request_ids[case] = request_id
        db.init_db()
        for case, request_id in request_ids.items():
            with self.subTest(case=case):
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual(row['strm_status'], 'skipped' if case == 'skipped' else 'failed')
                self.assertEqual(row['notification_delivery_status'], '')

    def test_other_backend_failure_is_preserved_but_old_qb_alert_is_not_sent(self):
        request_id, event_key = self.request(gy='failed')
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row['notification_delivery_status'], 'pending')
        self.assertIn(request_id, [value['id'] for value in download_requests_repo.list_active_download_requests()])
        get_notification_result_3 = get_notification(event_key)
        assert get_notification_result_3 is not None
        self.assertEqual(get_notification_result_3['status'], 'suppressed')
        DownloadTracker()._update_request(row, [], [])
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_called_once()
        event = self.sender.call_args.args[0]
        self.assertEqual(dict(event.fields)['下载'], 'qB 已停止跟踪 · 光鸭 失败')
        self.assertNotIn('发现 qB 缺失', dict(event.fields))
        get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2['gy_status'], 'failed')

    def test_cancel_is_exact_and_leaves_another_pending_request_notification(self):
        first, first_key = self.request('a')
        second, second_key = self.request('b')
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        center.drain_telegram_notifications()
        self.sender.assert_called_once()
        self.assertEqual(dict(self.sender.call_args.args[0].fields)['媒体'], '通知任务 b')
        get_notification_result_4 = get_notification(first_key)
        assert get_notification_result_4 is not None
        self.assertEqual(get_notification_result_4['status'], 'suppressed')
        get_notification_result_5 = get_notification(second_key)
        assert get_notification_result_5 is not None
        self.assertEqual(get_notification_result_5['status'], 'sent')
        get_download_request_result_3 = download_requests_repo.get_download_request(second)
        assert get_download_request_result_3 is not None
        self.assertEqual(get_download_request_result_3['qb_status'], 'manual_review')
        get_download_request_result_4 = download_requests_repo.get_download_request(first)
        assert get_download_request_result_4 is not None
        self.assertEqual(get_download_request_result_4['qb_status'], 'cancelled')

    def test_other_backend_still_running_gets_latest_processing_projection(self):
        request_id, event_key = self.request(gy='downloading')
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        tracker = DownloadTracker()
        with patch.object(tracker, '_match_gy', return_value=None):
            tracker._update_request(download_requests_repo.get_download_request(request_id), [], [], gy_available=False)
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_called_once()
        event = self.sender.call_args.args[0]
        self.assertEqual(dict(event.fields)['下载'], 'qB 已停止跟踪 · 光鸭 下载中')
        get_download_request_result_5 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5['gy_status'], 'downloading')

    def test_legacy_cancelled_row_and_stale_snapshot_repair_through_original_producer(self):
        request_id, event_key = self.request(gy='failed')
        # 模拟旧备份里的混合状态：不调用新撤销方法，不预先设置刷新标记。
        download_requests_repo.update_download_request(request_id, qb_status='cancelled', status='failed')
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_not_called()
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row['notification_delivery_status'], 'pending')
        DownloadTracker()._update_request(row, [], [])
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_called_once()
        self.assertEqual(dict(self.sender.call_args.args[0].fields)['下载'], 'qB 已停止跟踪 · 光鸭 失败')

    def test_cancel_after_claim_is_checked_before_transport(self):
        request_id, event_key = self.request()
        claimed = center.claim_due_notifications(event_key=event_key)[0]
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        center._dispatch_item(claimed)
        self.sender.assert_not_called()
        self.editor.assert_not_called()
        get_notification_result_6 = get_notification(event_key)
        assert get_notification_result_6 is not None
        self.assertEqual(get_notification_result_6['status'], 'suppressed')
        get_download_request_result_6 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_6 is not None
        self.assertEqual(get_download_request_result_6['status'], 'cancelled')

    def test_unknown_send_is_never_replayed_to_refresh_other_backend(self):
        request_id, event_key = self.request(gy='failed')
        self.sender.return_value = TelegramSendResult(ok=False, error='ReadTimeout', status_code=408)
        center.drain_telegram_notifications(event_key=event_key)
        get_notification_result_7 = get_notification(event_key)
        assert get_notification_result_7 is not None
        self.assertEqual(get_notification_result_7['status'], 'outcome_unknown')
        download_requests_repo.cancel_qb_download_tracking(['a'*40])
        DownloadTracker()._update_request(download_requests_repo.get_download_request(request_id), [], [])
        db.init_db()
        center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_called_once()
        latest = get_notification(event_key)
        assert latest is not None
        self.assertEqual(latest['status'], 'outcome_unknown')
        self.assertIn('已停止跟踪', latest['event_json'])

    def test_download_state_read_failure_does_not_send_unverified_old_message(self):
        _, event_key = self.request()
        with patch.object(download_requests_repo, 'get_download_request', side_effect=RuntimeError('temporary DB error')):
            center.drain_telegram_notifications(event_key=event_key)
        self.sender.assert_not_called()
        get_notification_result_8 = get_notification(event_key)
        assert get_notification_result_8 is not None
        self.assertEqual(get_notification_result_8['status'], 'retry_wait')
