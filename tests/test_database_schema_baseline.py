"""首个正式 SQLite schema 基线契约。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.repositories import media_proxy as media_proxy_repo
from app.repositories import agent_download_verification as agent_download_verification_repo
from app.repositories import agent_library_patrol as agent_library_patrol_repo
from app import database_migrations
from app import runtime_paths as runtime_paths_module
from app.modules.backup import BackupError, restore_backup, verify_backup
from app.runtime_paths import RuntimePaths
from tests.support import IsolatedDatabaseTestCase
from tests.support import seed_rss_entry_state


class DatabaseSchemaBaselineTests(IsolatedDatabaseTestCase):
    def test_current_schema_number_cannot_initialize_an_unrelated_database(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "inventory.db"
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE inventory(name TEXT)")
                conn.execute("INSERT INTO inventory VALUES ('keep')")
                conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
            path.chmod(0o640)
            before = path.read_bytes()
            with mock.patch.object(db, "resolve_db_path", return_value=path):
                with self.assertRaisesRegex(RuntimeError, "MediaFlux 整理日志结构"):
                    db.init_db()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_v46_downloads_keep_receipts_and_default_to_rule_selection(self):
        request_id, _ = download_requests_repo.create_download_request("historical-offline", "magnet")
        download_requests_repo.update_download_request(
            request_id, status="completed", gy_status="completed", gy_task_id="provider-task",
        )
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE download_requests DROP COLUMN gy_offline_selection")
            conn.execute("PRAGMA user_version=46")

        db.init_db()

        with db.get_conn() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        assert (row["gy_offline_selection"], row["gy_task_id"], row["gy_status"]) == ("", "provider-task", "completed")

    def test_v43_downloads_keep_existing_receipts_and_unknown_qb_directory(self):
        subscription_id = rss_repo.add_rss_subscription(
            "旧订阅", "https://feed.invalid/rss", download_method="qb", qb_save_path="/current/rss",
        )
        request_id, _ = download_requests_repo.create_download_request(
            "historical-qb", "magnet", origin=f"rss:{subscription_id}",
        )
        entry_id = rss_repo.add_rss_entry_with_media(subscription_id, "旧条目", "old-qb")["id"]
        seed_rss_entry_state(entry_id, "submitting")
        rss_repo.bind_rss_entry_download(entry_id, "historical-qb", "qb")
        download_requests_repo.update_download_request(request_id, status="failed", targets="qb", qb_status="failed")
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE download_requests DROP COLUMN qb_save_path")
            conn.execute("PRAGMA user_version=43")

        db.init_db()

        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            request = conn.execute(
                "SELECT id,qb_status,qb_save_path FROM download_requests WHERE id=?", (request_id,),
            ).fetchone()
            self.assertEqual(tuple(request), (request_id, "failed", None))
            entry = conn.execute(
                "SELECT download_request_id,download_backend FROM rss_entries WHERE id=?", (entry_id,),
            ).fetchone()
            self.assertEqual(tuple(entry), (request_id, "qb"))
        self.assertTrue(download_requests_repo.claim_download_request(
            download_requests_repo.create_download_request("new-qb", "magnet")[0], "qb",
        ))
        current = download_requests_repo.get_download_request_by_request_key("new-qb")
        assert current is not None
        self.assertEqual(current["qb_save_path"], "")

    def test_v37_and_unversioned_verification_jobs_migrate_targets_without_losing_receipts(self):
        for version in (37, 0):
            with self.subTest(version=version):
                request_id, _ = download_requests_repo.create_download_request(f"verification-v{version}", "magnet", origin="agent")
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM agent_download_verification_notification_outbox")
                    conn.execute("DROP TABLE agent_download_verifications")
                    conn.execute("CREATE TABLE agent_download_verifications ("
                        "request_id INTEGER PRIMARY KEY,title TEXT NOT NULL,tmdb_id TEXT NOT NULL,"
                        "season INTEGER NOT NULL,episode INTEGER NOT NULL,as_of TEXT NOT NULL,library_name TEXT NOT NULL DEFAULT '',"
                        "owner TEXT NOT NULL DEFAULT '',chat_id TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'pending',"
                        "result TEXT NOT NULL DEFAULT '',attempts INTEGER NOT NULL DEFAULT 0,lease_generation INTEGER NOT NULL DEFAULT 0,"
                        "next_check_at TEXT NOT NULL,last_checked_at TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "FOREIGN KEY(request_id) REFERENCES download_requests(id) ON DELETE CASCADE)")
                    conn.execute("INSERT INTO agent_download_verifications VALUES(?, 'The Show','123',2,3,'2026-08-03','Library',"
                                 "'owner','100','retry_wait','missing',3,7,?,?,?,?)", (request_id, *(db.now(),) * 4))
                    payload = json.dumps({"title": "The Show", "season": 2, "episode": 3,
                                          "status": "attention", "result": "missing", "attempts": 3})
                    conn.execute("INSERT INTO agent_download_verification_notification_outbox("
                                 "request_id,owner,chat_id,payload_json,status,attempts,lease_generation,next_attempt_at,created_at,updated_at) "
                                 "VALUES(?,'owner','100',?,'retry_wait',2,9,?,?,?)", (request_id, payload, *(db.now(),) * 3))
                    conn.execute(f"PRAGMA user_version={version}")
                db.init_db()
                with db.get_conn() as conn:
                    row = dict(conn.execute("SELECT * FROM agent_download_verifications").fetchone())
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                    self.assertFalse({"title", "tmdb_id", "season", "episode", "as_of", "library_name"} & set(row))
                    self.assertEqual(json.loads(row["targets_json"]), [{"title": "The Show", "tmdb_id": "123", "season": 2,
                        "episode": 3, "as_of": "2026-08-03", "library_name": "Library", "result": "missing"}])
                    self.assertEqual((row["status"], row["attempts"], row["lease_generation"], row["owner"]), ("retry_wait", 3, 7, "owner"))
                    outbox = dict(conn.execute("SELECT * FROM agent_download_verification_notification_outbox").fetchone())
                    self.assertEqual((outbox["status"], outbox["attempts"], outbox["lease_generation"]), ("retry_wait", 2, 9))
                    self.assertEqual(json.loads(outbox["payload_json"])["targets"], [
                        {"title": "The Show", "season": 2, "episode": 3, "result": "missing"},
                    ])
                db.init_db()
                verification = agent_download_verification_repo.get_agent_download_verification(request_id)
                assert verification is not None
                self.assertEqual(len(verification["targets"]), 1)

    def test_legacy_metadata_queue_gains_policy_column_on_cold_restart(self) -> None:
        import subprocess
        import sys

        with db.get_conn() as fresh:
            column = next(row for row in fresh.execute("PRAGMA table_info(strm_metadata_queue)")
                          if row["name"] == "refresh_policy_json")
            self.assertEqual(tuple(column)[2:5], ("TEXT", 1, "'{}'"))

        with tempfile.TemporaryDirectory(prefix="mediaflux-legacy-metadata-policy-") as root:
            path = Path(root) / "legacy.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(db._SCHEMA.replace(
                    "    refresh_policy_json TEXT NOT NULL DEFAULT '{}',\n", "",
                ))
                self.assertNotIn("refresh_policy_json", {
                    row[1] for row in conn.execute("PRAGMA table_info(strm_metadata_queue)")
                })
                conn.execute(
                    "INSERT INTO strm_metadata_queue(source_id,source_name,file_id,parent_id,"
                    "filename,etag,size,rel_dir,target_rel_path,next_attempt_at,created_at,updated_at) "
                    "VALUES('source','整理','meta','source','Movie.nfo','m1',8,'Movie',"
                    "'光鸭云盘/Movie/Movie.nfo',?,?,?)", (db.now(),) * 3,
                )
                conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
                conn.commit()
            finally:
                conn.close()

            script = r"""
import tests
import socket, sys
from pathlib import Path
from unittest.mock import patch
from app import database as db
from app.clients.guangya import GuangYaFile
from app.modules.strm_metadata_worker import STRMMetadataWorker
from tests.test_strm_metadata_queue import _Response, _TreeClient
socket.socket.connect=lambda *_a,**_k: (_ for _ in ()).throw(AssertionError("network forbidden"))
db.configure_database(Path(sys.argv[1]), test_mode=True)
db.init_db()
worker = STRMMetadataWorker()
worker._client = _TreeClient({"source": [GuangYaFile("meta", "Movie.nfo", False, 8, "m1", "source")]})
with patch("app.modules.strm_metadata_worker.get_bool", return_value=True), \
     patch("app.modules.strm_metadata_worker.get", side_effect=lambda k,d="": {"STRM_ROOT":sys.argv[2], "STRM_METADATA_EXTS":"nfo"}.get(k,d)), \
     patch("app.modules.strm.requests.get", return_value=_Response()), \
     patch.object(worker, "_flush_media_refresh"):
    assert worker._process_one()
"""
            result = subprocess.run(
                [sys.executable, "-c", script, str(path), root],
                timeout=20, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            conn = sqlite3.connect(path)
            try:
                columns = {row[1]: row for row in conn.execute("PRAGMA table_info(strm_metadata_queue)")}
                self.assertIn("refresh_policy_json", columns)
                # 复用既有补列机制：历史表添加类型和默认值，不重建旧表约束。
                self.assertEqual(columns["refresh_policy_json"][2], "TEXT")
                self.assertEqual(columns["refresh_policy_json"][4], "'{}'")
                self.assertEqual(conn.execute(
                    "SELECT source_id,file_id,status,refresh_policy_json FROM strm_metadata_queue"
                ).fetchall(), [("source", "meta", "completed", "{}")])
                self.assertEqual(conn.execute(
                    "SELECT path,allow_emby FROM strm_refresh_outbox"
                ).fetchall(), [(str(Path(root) / "光鸭云盘/Movie/Movie.nfo"), 1)])
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            finally:
                conn.close()

    def test_v33_patrol_cycle_migration_preserves_progress_and_cold_identity(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-patrol-cycle-v34-") as root:
            path = Path(root) / "v33.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(db._SCHEMA.replace("    cycle_run_id INTEGER,\n", ""))
                conn.execute(
                    "INSERT INTO agent_library_patrol(patrol_key,status,next_run_at,cycle_as_of,"
                    "cycle_cursor_tmdb_id,cycle_accumulator_json,cycle_started_at,created_at,updated_at) "
                    "VALUES('default','running',?,'2026-08-03','12345',?, ?,?,?)",
                    ("2026-08-03 12:00:00", '{"kept":"progress"}', *("2026-08-03 12:00:00",) * 3),
                )
                conn.execute("PRAGMA user_version=33")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                row = agent_library_patrol_repo.get_agent_library_patrol()
                assert row is not None
                self.assertEqual(row["cycle_cursor_tmdb_id"], "12345")
                self.assertEqual(row["cycle_accumulator_json"], '{"kept":"progress"}')
                run = db.get_task_run(int(row["cycle_run_id"]))
                assert run is not None
                self.assertEqual(run["task_name"], "agent_library_patrol")
                self.assertEqual(run["result"], row["cycle_accumulator_json"])
                claimed = agent_library_patrol_repo.claim_due_agent_library_patrol(current_time=db.now())
                assert claimed is not None
                self.assertEqual(claimed["cycle_run_id"], run["id"])
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v32_database_migrates_agent_kernel_due_expression_index(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-kernel-due-v33-") as root:
            path = Path(root) / "v32.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(db._SCHEMA)
                conn.execute(
                    "DROP INDEX idx_agent_kernel_effect_next_poll_at"
                )
                conn.execute(
                    "INSERT INTO agent_kernel_sessions"
                    "(owner_digest,session_digest,generation,state_json,state_hmac,updated_at) "
                    "VALUES('owner-digest','session-digest',4,'{}','legacy-hmac',1)"
                )
                conn.execute("PRAGMA user_version=32")
                conn.commit()
            finally:
                conn.close()

            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    index = migrated.execute(
                        "SELECT sql FROM sqlite_master WHERE type='index' "
                        "AND name='idx_agent_kernel_effect_next_poll_at'"
                    ).fetchone()
                    preserved = migrated.execute(
                        "SELECT generation,state_json,state_hmac FROM agent_kernel_sessions "
                        "WHERE owner_digest='owner-digest' AND session_digest='session-digest'"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                assert (index) is not None
                self.assertIn("json_valid(state_json)", index["sql"])
                self.assertIn("$.metadata.effect_next_poll_at", index["sql"])
                self.assertEqual(
                    tuple(preserved), (4, "{}", "legacy-hmac"),
                )
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v18_strm_refresh_outbox_is_migrated_without_dual_track(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                "CREATE TABLE strm_metadata_refresh_outbox ("
                "path TEXT PRIMARY KEY,created_at TEXT NOT NULL,"
                "updated_at TEXT NOT NULL);"
                "INSERT INTO strm_metadata_refresh_outbox(path,created_at,updated_at) "
                "VALUES('/data/strm/剧集/作品','2026-08-31 23:59:00',"
                "'2026-09-01 00:00:00');"
            )

            database_migrations._migrate_strm_refresh_outbox_v19(conn)

            rows = conn.execute(
                "SELECT path,allow_emby,created_at,updated_at "
                "FROM strm_refresh_outbox"
            ).fetchall()
            legacy = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='strm_metadata_refresh_outbox'"
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(
            rows,
            [(
                "/data/strm/剧集/作品",
                1,
                "2026-08-31 23:59:00",
                "2026-09-01 00:00:00",
            )],
        )
        self.assertIsNone(legacy)

    @staticmethod
    def _create_legacy_organize_notification_outbox(
        conn: sqlite3.Connection,
    ) -> None:
        conn.executescript(
            "CREATE TABLE organize_notification_outbox ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "idempotency_key TEXT NOT NULL UNIQUE,chat_id TEXT NOT NULL DEFAULT '',"
            "body TEXT NOT NULL,image_url TEXT NOT NULL DEFAULT '',"
            "status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,"
            "lease_generation INTEGER NOT NULL DEFAULT 0,next_attempt_at TEXT NOT NULL,"
            "last_error TEXT NOT NULL DEFAULT '',sent_at TEXT,created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL);"
        )

    @staticmethod
    def _insert_legacy_organize_notification(
        conn: sqlite3.Connection,
        *,
        key: str,
        status: str = "pending",
        body: str = "整理完成",
        last_error: str = "",
        sent_at: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO organize_notification_outbox("
            "idempotency_key,chat_id,body,image_url,status,attempts,lease_generation,"
            "next_attempt_at,last_error,sent_at,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key, "100", body, "poster.jpg", status, 2, 3,
                "2026-09-01 12:00:00", last_error, sent_at,
                "2026-09-01 11:00:00", "2026-09-01 11:30:00",
            ),
        )

    def test_v12_subscription_notification_outbox_migrates_inconclusive(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                "CREATE TABLE media_subscription_notification_outbox ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT NOT NULL UNIQUE,"
                "subscription_id INTEGER NOT NULL,subscription_revision INTEGER NOT NULL,"
                "run_id INTEGER,event_type TEXT NOT NULL CHECK(event_type IN "
                "('missing','satisfied','error')),payload_json TEXT NOT NULL DEFAULT '{}',"
                "status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN "
                "('pending','sending','retry_wait','sent','failed','discarded')),"
                "attempts INTEGER NOT NULL DEFAULT 0,lease_generation INTEGER NOT NULL DEFAULT 0,"
                "lease_until TEXT NOT NULL DEFAULT '',next_attempt_at TEXT NOT NULL,"
                "last_error TEXT NOT NULL DEFAULT '',sent_at TEXT,created_at TEXT NOT NULL,"
                "updated_at TEXT NOT NULL);"
                "CREATE INDEX idx_media_subscription_notification_due ON "
                "media_subscription_notification_outbox(status,next_attempt_at,id);"
                "CREATE INDEX idx_media_subscription_notification_subscription ON "
                "media_subscription_notification_outbox(subscription_id,id DESC);"
                "INSERT INTO media_subscription_notification_outbox("
                "event_key,subscription_id,subscription_revision,event_type,next_attempt_at,"
                "created_at,updated_at) VALUES('old',1,1,'missing','now','now','now');"
            )

            database_migrations._migrate_media_subscription_notification_outbox_v13(conn)
            conn.execute(
                "INSERT INTO media_subscription_notification_outbox("
                "event_key,subscription_id,subscription_revision,event_type,next_attempt_at,"
                "created_at,updated_at) VALUES('new',1,1,'inconclusive','now','now','now')"
            )
            rows = conn.execute(
                "SELECT event_key,event_type FROM media_subscription_notification_outbox "
                "ORDER BY id"
            ).fetchall()
            indexes = {
                str(row[1]) for row in conn.execute(
                    "PRAGMA index_list(media_subscription_notification_outbox)"
                )
            }
        finally:
            conn.close()

        self.assertEqual(rows, [("old", "missing"), ("new", "inconclusive")])
        self.assertIn("idx_media_subscription_notification_due", indexes)
        self.assertIn("idx_media_subscription_notification_subscription", indexes)

    def test_v13_confirmation_schema_gains_parent_rollup_columns(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                "CREATE TABLE organize_confirmations ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "token TEXT NOT NULL UNIQUE"
                ");"
                "INSERT INTO organize_confirmations(token) VALUES('keep-me');"
            )

            database_migrations._migrate_organize_confirmation_rollup_v14(conn)

            columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info(organize_confirmations)"
                )
            }
            indexes = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA index_list(organize_confirmations)"
                )
            }
            preserved = conn.execute(
                "SELECT token,organize_task_id,rollup_applied "
                "FROM organize_confirmations"
            ).fetchone()
        finally:
            conn.close()

        self.assertTrue({"organize_task_id", "rollup_applied"}.issubset(columns))
        self.assertIn("idx_organize_confirmations_organize_task", indexes)
        self.assertEqual(preserved, ("keep-me", "", 0))

    def test_v15_organize_notification_outbox_moves_to_unified_queue(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            self._create_legacy_organize_notification_outbox(conn)
            self._insert_legacy_organize_notification(
                conn, key="organize-summary:task-1:100",
                status="retry_wait", last_error="temporary",
            )

            database_migrations._migrate_retire_organize_notification_outbox_v15(conn)

            old_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='organize_notification_outbox'"
            ).fetchone()
            row = conn.execute(
                "SELECT topic,importance,chat_id,event_json,status,attempts,"
                "lease_generation,last_error FROM telegram_notification_outbox"
            ).fetchone()
        finally:
            conn.close()

        self.assertIsNone(old_table)
        assert (row) is not None
        assert row is not None
        self.assertEqual(row[:3], ("organize", "result", "100"))
        event = json.loads(row[3])
        self.assertEqual(event["lines"], ["整理完成"])
        self.assertEqual(event["image_url"], "poster.jpg")
        self.assertEqual(row[4:], ("retry_wait", 2, 3, "temporary"))

    def test_v15_organize_notification_status_mapping_is_complete(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            self._create_legacy_organize_notification_outbox(conn)
            for status in ("pending", "retry_wait", "sending", "sent", "failed"):
                self._insert_legacy_organize_notification(
                    conn, key=f"status:{status}", status=status,
                    sent_at=("2026-09-01 12:01:00" if status == "sent" else None),
                )
            database_migrations._migrate_retire_organize_notification_outbox_v15(conn)
            rows = conn.execute(
                "SELECT status,delivered_revision,last_error "
                "FROM telegram_notification_outbox ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual(
            [row[0] for row in rows],
            ["pending", "retry_wait", "outcome_unknown", "sent", "failed"],
        )
        self.assertEqual([row[1] for row in rows], [0, 0, 0, 1, 0])
        self.assertEqual(rows[2][2], "DeliveryOutcomeUnknown")

    def test_v15_organize_notification_html_becomes_safe_event_text(self) -> None:
        from app.modules.telegram_notification_center import (
            deserialize_notification_event,
        )
        from app.notifier import render_event

        conn = sqlite3.connect(":memory:")
        try:
            self._create_legacy_organize_notification_outbox(conn)
            self._insert_legacy_organize_notification(
                conn, key="html",
                body=(
                    "<b>✅ 光鸭整理完成</b>\n"
                    "- <b>结果：</b> 1 个 &amp; 安全"
                ),
            )
            database_migrations._migrate_retire_organize_notification_outbox_v15(conn)
            payload = conn.execute(
                "SELECT event_json FROM telegram_notification_outbox"
            ).fetchone()[0]
        finally:
            conn.close()

        event = deserialize_notification_event(payload)
        self.assertEqual(event.title, "✅ 光鸭整理完成")
        self.assertEqual(event.lines, ("- 结果： 1 个 & 安全",))
        rendered = render_event(event)
        self.assertNotIn("&lt;b&gt;", rendered)
        self.assertIn("1 个 &amp; 安全", rendered)

    def test_v15_organize_notification_key_collision_preserves_source(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            self._create_legacy_organize_notification_outbox(conn)
            key = "collision"
            self._insert_legacy_organize_notification(conn, key=key)
            database_migrations._migrate_telegram_notification_outbox_v12(conn)
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO telegram_notification_outbox("
                "event_key,event_json,next_attempt_at,created_at,updated_at"
                ") VALUES(?,?,?,?,?)",
                (
                    f"retired-organize:{digest}", "{}",
                    "2026-09-01 12:00:00", "2026-09-01 11:00:00",
                    "2026-09-01 11:00:00",
                ),
            )

            with self.assertRaisesRegex(sqlite3.IntegrityError, "保留源表"):
                database_migrations._migrate_retire_organize_notification_outbox_v15(conn)

            old_count = conn.execute(
                "SELECT COUNT(*) FROM organize_notification_outbox"
            ).fetchone()[0]
            target_count = conn.execute(
                "SELECT COUNT(*) FROM telegram_notification_outbox"
            ).fetchone()[0]
            old_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='organize_notification_outbox'"
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(old_count, 1)
        self.assertEqual(target_count, 1)
        self.assertEqual(old_table, (1,))

    def test_v16_retires_independent_telegram_write_confirmation_table(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(
                "CREATE TABLE telegram_write_confirmations ("
                "action_id TEXT PRIMARY KEY,group_id TEXT NOT NULL,"
                "owner_digest TEXT NOT NULL,decision TEXT NOT NULL,"
                "operation TEXT NOT NULL,value_json TEXT NOT NULL DEFAULT '{}',"
                "expires_at REAL NOT NULL,created_at TEXT NOT NULL);"
                "INSERT INTO telegram_write_confirmations("
                "action_id,group_id,owner_digest,decision,operation,expires_at,created_at"
                ") VALUES('old','group','digest','confirm','rss_refresh',1,'now');"
            )

            database_migrations._migrate_retire_telegram_write_confirmations_v16(conn)

            retired = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='telegram_write_confirmations'"
            ).fetchone()
            self.assertIsNone(retired)
        finally:
            conn.close()

    def test_rss_backend_claim_migration_converges_unknown_entries(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(
                "CREATE TABLE rss_entries ("
                "id INTEGER PRIMARY KEY,status TEXT,processed INTEGER,"
                "processed_at TEXT,submitted_at TEXT,failure_code TEXT,"
                "failure_retryable INTEGER,failed_at TEXT);"
                "INSERT INTO rss_entries VALUES("
                "1,'submitting',0,NULL,'2026-01-01 00:00:00','',0,NULL);"
                "INSERT INTO rss_entries VALUES("
                "2,'downloaded',1,'2026-01-01 00:00:01',"
                "'2026-01-01 00:00:00','',0,NULL);"
                "CREATE TABLE rss_qb_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER,status TEXT);"
                "INSERT INTO rss_qb_download_claims VALUES('hash-1',1,'submitting');"
                "CREATE TABLE rss_guangya_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER,status TEXT);"
                "INSERT INTO rss_guangya_download_claims VALUES('hash-2',2,'submitted');"
            )

            database_migrations._migrate_unify_rss_download_requests_v20(conn)

            tables = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            unresolved = conn.execute(
                "SELECT status,processed,failure_code,failure_retryable "
                "FROM rss_entries WHERE id=1"
            ).fetchone()
            completed = conn.execute(
                "SELECT status,processed FROM rss_entries WHERE id=2"
            ).fetchone()
            self.assertNotIn("rss_qb_download_claims", tables)
            self.assertNotIn("rss_guangya_download_claims", tables)
            self.assertEqual(unresolved["status"], "failed")
            self.assertEqual(unresolved["processed"], 0)
            self.assertEqual(
                unresolved["failure_code"], "submission_outcome_unknown"
            )
            self.assertEqual(unresolved["failure_retryable"], 0)
            self.assertEqual(completed["status"], "downloaded")
            self.assertEqual(completed["processed"], 1)
        finally:
            conn.close()

    def test_rss_claim_migration_preserves_dedupe_without_replaying_history(
        self,
    ) -> None:
        infohash = "a" * 40
        uncertain_hash = "b" * 40
        qb_sub = rss_repo.add_rss_subscription(
            name="Legacy qB", urls="https://example.com/qb.xml", download_method="qb"
        )
        gy_sub = rss_repo.add_rss_subscription(
            name="Legacy GuangYa",
            urls="https://example.com/gy.xml",
            download_method="guangya",
        )
        qb_entry = rss_repo.add_rss_entry_with_media(
            qb_sub,
            "Legacy qB item",
            "legacy-qb",
            payload=json.dumps({"torrent_url": f"magnet:?xt=urn:btih:{infohash}"}),
        )["id"]
        gy_entry = rss_repo.add_rss_entry_with_media(
            gy_sub,
            "Legacy GuangYa item",
            "legacy-gy",
            payload=json.dumps({"torrent_url": f"magnet:?xt=urn:btih:{infohash}"}),
        )["id"]
        uncertain_entry = rss_repo.add_rss_entry_with_media(
            qb_sub,
            "Legacy uncertain item",
            "legacy-uncertain",
            payload=json.dumps({
                "torrent_url": f"https://example.com/{uncertain_hash}.torrent"
            }),
        )["id"]
        assert qb_entry is not None and gy_entry is not None
        assert uncertain_entry is not None
        seed_rss_entry_state(qb_entry, "downloaded")
        seed_rss_entry_state(gy_entry, "downloaded")
        seed_rss_entry_state(uncertain_entry, "submitting")

        with db.get_conn() as conn:
            conn.executescript(
                "CREATE TABLE rss_qb_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER NOT NULL,"
                "lease_token TEXT NOT NULL,status TEXT NOT NULL,"
                "created_at TEXT NOT NULL,updated_at TEXT NOT NULL);"
                "CREATE TABLE rss_guangya_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER NOT NULL,"
                "lease_token TEXT NOT NULL,status TEXT NOT NULL,"
                "created_at TEXT NOT NULL,updated_at TEXT NOT NULL);"
            )
            conn.executemany(
                "INSERT INTO rss_qb_download_claims VALUES(?,?,?,?,?,?)",
                [
                    (infohash, qb_entry, "lease-qb", "submitted",
                     "2026-08-01 00:00:00", "2026-08-01 00:00:01"),
                    (uncertain_hash, uncertain_entry, "lease-unknown", "unknown",
                     "2026-08-01 00:01:00", "2026-08-01 00:01:01"),
                ],
            )
            conn.execute(
                "INSERT INTO rss_guangya_download_claims VALUES(?,?,?,?,?,?)",
                (infohash, gy_entry, "lease-gy", "submitted",
                 "2026-08-01 00:00:00", "2026-08-01 00:00:02"),
            )

            database_migrations._migrate_unify_rss_download_requests_v20(conn)

            canonical_key = hashlib.sha256(
                f"btih:{infohash}".encode("utf-8")
            ).hexdigest()
            request = conn.execute(
                "SELECT * FROM download_requests WHERE request_key=?",
                (canonical_key,),
            ).fetchone()
            uncertain_key = hashlib.sha256(
                f"btih:{uncertain_hash}".encode("utf-8")
            ).hexdigest()
            uncertain = conn.execute(
                "SELECT * FROM download_requests WHERE request_key=?",
                (uncertain_key,),
            ).fetchone()
            uncertain_rss = conn.execute(
                "SELECT status,processed,failure_code,failure_retryable "
                "FROM rss_entries WHERE id=?",
                (uncertain_entry,),
            ).fetchone()

        assert (request) is not None
        self.assertEqual(request["targets"], "both")
        self.assertEqual(request["status"], "completed")
        self.assertEqual(request["qb_status"], "completed")
        self.assertEqual(request["gy_status"], "completed")
        self.assertEqual(request["qb_task_id"], infohash)
        self.assertEqual(request["local_import_status"], "skipped")
        self.assertEqual(request["organize_started"], 1)
        self.assertEqual(request["organize_status"], "skipped")
        active_ids = {
            int(row["id"])
            for row in download_requests_repo.list_active_download_requests(include_local_import=True)
        }
        self.assertNotIn(int(request["id"]), active_ids)
        assert (uncertain) is not None
        self.assertEqual(uncertain["status"], "manual_review")
        self.assertEqual(uncertain["qb_status"], "manual_review")
        self.assertEqual(uncertain_rss["status"], "failed")
        self.assertEqual(uncertain_rss["processed"], 0)
        self.assertEqual(
            uncertain_rss["failure_code"], "submission_outcome_unknown"
        )
        self.assertEqual(uncertain_rss["failure_retryable"], 0)

    def test_rss_claim_migration_merges_preexisting_unified_requests(self) -> None:
        hashes = {
            "gy_into_qb": "c" * 40,
            "qb_into_gy": "d" * 40,
            "uncertain_qb": "e" * 40,
        }
        subscription_id = rss_repo.add_rss_subscription(
            name="Legacy mixed backends",
            urls="https://example.com/legacy.xml",
            download_method="both",
        )
        entry_ids: dict[str, int] = {}
        request_ids: dict[str, int] = {}
        for label, infohash in hashes.items():
            entry_id = rss_repo.add_rss_entry_with_media(
                subscription_id,
                label,
                f"legacy-{label}",
                payload=json.dumps({
                    "torrent_url": f"magnet:?xt=urn:btih:{infohash}"
                }),
            )["id"]
            assert entry_id is not None
            entry_ids[label] = entry_id
            if label != "uncertain_qb":
                seed_rss_entry_state(entry_id, "downloaded")
            else:
                seed_rss_entry_state(entry_id, "submitting")

            canonical_key = hashlib.sha256(
                f"btih:{infohash}".encode("utf-8")
            ).hexdigest()
            request_id, created = download_requests_repo.create_download_request(
                canonical_key,
                "magnet",
                title=label,
                source_value=f"magnet:?xt=urn:btih:{infohash}",
                origin=f"rss:{subscription_id}",
            )
            self.assertTrue(created)
            request_ids[label] = request_id

        download_requests_repo.update_download_request(
            request_ids["gy_into_qb"],
            targets="qb",
            status="completed",
            qb_status="completed",
            local_import_status="completed",
            completed_at="2026-08-02 00:00:00",
        )
        download_requests_repo.update_download_request(
            request_ids["qb_into_gy"],
            targets="guangya",
            status="completed",
            gy_status="completed",
            organize_started=1,
            organize_status="completed",
            completed_at="2026-08-02 00:00:00",
        )
        download_requests_repo.update_download_request(
            request_ids["uncertain_qb"],
            targets="qb",
            status="completed",
            qb_status="completed",
            local_import_status="completed",
            error="现有完成态不得被旧未知 claim 覆盖",
            completed_at="2026-08-02 00:00:00",
        )

        with db.get_conn() as conn:
            conn.executescript(
                "CREATE TABLE rss_qb_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER NOT NULL,"
                "lease_token TEXT NOT NULL,status TEXT NOT NULL,"
                "created_at TEXT NOT NULL,updated_at TEXT NOT NULL);"
                "CREATE TABLE rss_guangya_download_claims ("
                "infohash TEXT PRIMARY KEY,first_entry_id INTEGER NOT NULL,"
                "lease_token TEXT NOT NULL,status TEXT NOT NULL,"
                "created_at TEXT NOT NULL,updated_at TEXT NOT NULL);"
            )
            conn.executemany(
                "INSERT INTO rss_qb_download_claims VALUES(?,?,?,?,?,?)",
                [
                    (
                        hashes["qb_into_gy"], entry_ids["qb_into_gy"],
                        "lease-qb", "submitted", "2026-08-01 00:00:00",
                        "2026-08-01 00:00:01",
                    ),
                    (
                        hashes["uncertain_qb"], entry_ids["uncertain_qb"],
                        "lease-unknown", "unknown", "2026-08-01 00:00:00",
                        "2026-08-01 00:00:01",
                    ),
                ],
            )
            conn.execute(
                "INSERT INTO rss_guangya_download_claims VALUES(?,?,?,?,?,?)",
                (
                    hashes["gy_into_qb"], entry_ids["gy_into_qb"],
                    "lease-gy", "submitted", "2026-08-01 00:00:00",
                    "2026-08-01 00:00:01",
                ),
            )

            database_migrations._migrate_unify_rss_download_requests_v20(conn)

            rows = {
                str(row["title"]): row
                for row in conn.execute(
                    "SELECT * FROM download_requests WHERE id IN (?,?,?)",
                    tuple(request_ids.values()),
                ).fetchall()
            }
            request_count = int(conn.execute(
                "SELECT COUNT(*) FROM download_requests WHERE id IN (?,?,?)",
                tuple(request_ids.values()),
            ).fetchone()[0])

        self.assertEqual(request_count, 3)
        gy_into_qb = rows["gy_into_qb"]
        self.assertEqual(gy_into_qb["targets"], "both")
        self.assertEqual(gy_into_qb["status"], "completed")
        self.assertEqual(gy_into_qb["qb_status"], "completed")
        self.assertEqual(gy_into_qb["gy_status"], "completed")
        self.assertEqual(gy_into_qb["organize_status"], "skipped")

        qb_into_gy = rows["qb_into_gy"]
        self.assertEqual(qb_into_gy["targets"], "both")
        self.assertEqual(qb_into_gy["status"], "completed")
        self.assertEqual(qb_into_gy["qb_status"], "completed")
        self.assertEqual(qb_into_gy["gy_status"], "completed")
        self.assertEqual(qb_into_gy["qb_task_id"], hashes["qb_into_gy"])
        self.assertEqual(qb_into_gy["local_import_status"], "skipped")
        self.assertEqual(qb_into_gy["organize_status"], "completed")

        uncertain = rows["uncertain_qb"]
        self.assertEqual(uncertain["targets"], "qb")
        self.assertEqual(uncertain["status"], "completed")
        self.assertEqual(uncertain["qb_status"], "completed")
        self.assertEqual(uncertain["local_import_status"], "completed")
        self.assertEqual(
            uncertain["error"], "现有完成态不得被旧未知 claim 覆盖"
        )

    def test_fresh_database_contains_complete_v10_schema(self) -> None:
        with db.get_conn() as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            task_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(local_media_tasks)")
            }
            target_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(local_library_targets)")
            }
            playback_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(media_proxy_playback_records)")
            }
            mapping_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(media_external_ids)")
            }
            proxy_instance_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(media_proxy_instances)")
            }
            action_indexes = {
                str(row["name"])
                for row in conn.execute("PRAGMA index_list(agent_action_history)")
            }
            action_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(agent_action_history)")
            }
            confirmation_columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info(organize_confirmations)"
                )
            }
            organize_log_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(organize_log)")
            }
            rss_indexes = {
                str(row["name"]): int(row["unique"])
                for row in conn.execute("PRAGMA index_list(rss_entries)")
            }
            schema_objects = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
                )
            }

        self.assertEqual(version, db.SCHEMA_VERSION)
        self.assertNotIn("organize_notification_outbox", schema_objects)
        self.assertNotIn("telegram_write_confirmations", schema_objects)
        self.assertIn("telegram_notification_outbox", schema_objects)
        self.assertIn("rules_snapshot", task_columns)
        self.assertIn("recognition_summary", task_columns)
        self.assertIn("server_path", target_columns)
        self.assertIn("season_override", task_columns)
        self.assertIn("episode_override", task_columns)
        self.assertIn("confirmation_actor", task_columns)
        self.assertIn("session_id", playback_columns)
        self.assertIn("version", mapping_columns)
        self.assertIn("trust_forwarded_headers", proxy_instance_columns)
        self.assertIn("trusted_proxy_cidrs_json", proxy_instance_columns)
        self.assertIn("idx_agent_action_history_owner_id", action_indexes)
        self.assertIn("idx_agent_action_history_confirmation", action_indexes)
        self.assertIn("confirmation_id", action_columns)
        self.assertEqual(rss_indexes.get("idx_rss_entries_item_guid"), 1)
        self.assertEqual(rss_indexes.get("idx_rss_entries_failure_retry"), 0)
        self.assertTrue(
            {
                "organize_task_id",
                "rollup_applied",
                "review_status",
                "review_attempts",
                "review_result_json",
                "review_started_at",
                "review_completed_at",
                "confirmation_actor",
            }.issubset(
                confirmation_columns
            )
        )
        self.assertIn("confirmation_actor", organize_log_columns)
        self.assertIn(
            "idx_organize_confirmations_organize_task", schema_objects
        )
        self.assertIn(
            "idx_organize_confirmations_review_queue", schema_objects
        )
        self.assertTrue({
            "media_title_aliases",
            "idx_media_title_alias_lookup",
            "recognition_knowledge",
            "idx_recognition_knowledge_lookup",
            "idx_recognition_knowledge_source",
            "idx_media_probe_cache_fingerprint_updated",
            "agent_session_context_epochs",
            "agent_session_context_generation_sequence",
            "organize_operation_jobs",
            "idx_organize_operation_jobs_active_dedupe",
            "media_proxy_playback_sessions",
            "idx_media_proxy_records_session_id",
        }.issubset(schema_objects))

    def test_v014_release_schema_prebackup_restore_and_upgrade(self) -> None:
        fixture = (
            Path(__file__).parent
            / "fixtures"
            / "database"
            / "v0.1.4-schema.sql"
        )
        fixture_bytes = fixture.read_bytes()
        self.assertEqual(
            hashlib.sha256(fixture_bytes).hexdigest(),
            "025aaf682dc1ccb1cfe9733e928057727c76e54ce61898c89ed7b0c3577350e3",
        )

        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        previous_runtime_paths = runtime_paths_module._configured_paths

        def make_paths(root: Path) -> RuntimePaths:
            return RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "data",
                cache_dir=root / "data" / "cache",
                log_dir=root / "data" / "logs",
                strm_dir=root / "strm",
                trash_dir=root / "data" / "trash",
            )

        def assert_upgraded(path: Path) -> None:
            connection = sqlite3.connect(path)
            try:
                connection.row_factory = sqlite3.Row
                self.assertEqual(
                    int(connection.execute("PRAGMA user_version").fetchone()[0]),
                    db.SCHEMA_VERSION,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT value FROM settings_kv WHERE key='release_fixture_sentinel'"
                    ).fetchone()[0],
                    "preserved",
                )
                self.assertEqual(
                    tuple(connection.execute(
                        "SELECT context_type,context_generation "
                        "FROM agent_session_context WHERE owner_digest='release-owner'"
                    ).fetchone()),
                    ("patrol", 0),
                )
                self.assertEqual(
                    tuple(connection.execute(
                        "SELECT summary,confirmation_id FROM agent_action_history "
                        "WHERE owner_digest=?",
                        ("a" * 64,),
                    ).fetchone()),
                    ("v0.1.4 sentinel", ""),
                )
                assert (connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' "
                    "AND name='idx_agent_action_history_confirmation'"
                ).fetchone()) is not None
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok",
                )
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                connection.close()

        with tempfile.TemporaryDirectory(prefix="mediaflux-v014-upgrade-") as root:
            root_path = Path(root)
            source_paths = make_paths(root_path / "source")
            source_paths.ensure_writable_dirs()
            connection = sqlite3.connect(source_paths.database_path)
            try:
                connection.executescript(fixture_bytes.decode("utf-8"))
                connection.execute(
                    "INSERT INTO settings_kv(key,value,updated_at) VALUES(?,?,?)",
                    ("release_fixture_sentinel", "preserved", "2026-08-24"),
                )
                connection.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES(?,?,?,?,?)",
                    ("release-owner", "patrol", "{}", 9_999_999_999, "2026-08-24"),
                )
                connection.execute(
                    "INSERT INTO agent_action_history("
                    "owner_digest,tool_name,risk,status,ok,summary,started_at,finished_at"
                    ") VALUES(?,?,?,?,?,?,?,?)",
                    (
                        "a" * 64,
                        "rss.refresh_subscription",
                        "write",
                        "completed",
                        1,
                        "v0.1.4 sentinel",
                        "2026-08-24",
                        "2026-08-24",
                    ),
                )
                connection.execute("PRAGMA user_version=1")
                connection.commit()
            finally:
                connection.close()

            runtime_paths_module.configure_runtime_paths(source_paths)
            db.configure_database(source_paths.database_path, test_mode=False)
            try:
                with mock.patch.object(db, "_test_mode_enabled", return_value=False):
                    db.init_db()
                assert_upgraded(source_paths.database_path)

                backups = list(source_paths.backup_dir.glob(
                    f"mediaflux-*-pre-migration-1-to-{db.SCHEMA_VERSION}-*.zip"
                ))
                self.assertEqual(len(backups), 1)
                manifest = verify_backup(backups[0])
                self.assertEqual(manifest.payload["database_schema_version"], 1)

                restored_paths = make_paths(root_path / "restored")
                restored_paths.ensure_writable_dirs()
                restore_backup(restored_paths, backups[0])
                restored = sqlite3.connect(restored_paths.database_path)
                try:
                    self.assertEqual(
                        int(restored.execute("PRAGMA user_version").fetchone()[0]),
                        1,
                    )
                    self.assertEqual(
                        restored.execute(
                            "SELECT value FROM settings_kv "
                            "WHERE key='release_fixture_sentinel'"
                        ).fetchone()[0],
                        "preserved",
                    )
                finally:
                    restored.close()

                runtime_paths_module.configure_runtime_paths(restored_paths)
                db.configure_database(restored_paths.database_path, test_mode=False)
                with mock.patch.object(db, "_test_mode_enabled", return_value=False):
                    db.init_db()
                assert_upgraded(restored_paths.database_path)
            finally:
                runtime_paths_module.configure_runtime_paths(previous_runtime_paths)
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v1_agent_session_context_migrates_without_losing_rows(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v2-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('digest','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    preserved = migrated.execute(
                        "SELECT context_type FROM agent_session_context "
                        "WHERE owner_digest='digest'"
                    ).fetchone()
                    migrated.execute(
                        "INSERT INTO agent_session_context("
                        "owner_digest,context_type,payload,expires_at,created_at"
                        ") VALUES('digest','resource_candidates','{}',9999999999,'2026-08-01')"
                    )
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertEqual(preserved["context_type"], "patrol")
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_pre_migration_backup_failure_leaves_v1_database_untouched(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-backup-failure-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('preserved','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            backup = mock.Mock(side_effect=BackupError("injected backup failure"))
            try:
                with (
                    mock.patch.object(db, "_test_mode_enabled", return_value=False),
                    mock.patch("app.modules.backup.create_backup", backup),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "数据库迁移前备份失败",
                    ):
                        db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    table_sql = str(
                        conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type='table' "
                            "AND name='agent_session_context'"
                        ).fetchone()[0]
                    ).casefold()
                    preserved = conn.execute(
                        "SELECT owner_digest FROM agent_session_context"
                    ).fetchall()
                    legacy_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='agent_session_context_v1'"
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertIn("check", table_sql)
                self.assertEqual(preserved, [("preserved",)])
                self.assertIsNone(legacy_table)
                backup.assert_called_once()
                kwargs = backup.call_args.kwargs
                self.assertEqual(kwargs["reason"], f"pre-migration-1-to-{db.SCHEMA_VERSION}")
                self.assertFalse(kwargs["include_settings"])
                self.assertEqual(Path(kwargs["output"]).parent, path.parent / "backups")
                assert isinstance(kwargs["source_connection"], sqlite3.Connection)
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v2_generation_conflict_is_rejected_without_resetting_fence(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v2-generation-") as root:
            path = Path(root) / "v1-generation-conflict.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('same-row','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
                conn.execute(
                    "ALTER TABLE agent_session_context "
                    "RENAME TO agent_session_context_v1"
                )
                conn.execute(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL,"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "context_generation INTEGER NOT NULL DEFAULT 0,"
                    "created_at TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "id,owner_digest,context_type,payload,expires_at,"
                    "context_generation,created_at"
                    ") VALUES(1,'same-row','patrol','{}',9999999999,9,'2026-08-01')"
                )
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                with self.assertRaisesRegex(RuntimeError, "拒绝自动覆盖"):
                    db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    generation = int(
                        conn.execute(
                            "SELECT context_generation FROM agent_session_context WHERE id=1"
                        ).fetchone()[0]
                    )
                    legacy_owner = str(
                        conn.execute(
                            "SELECT owner_digest FROM agent_session_context_v1 WHERE id=1"
                        ).fetchone()[0]
                    )
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertEqual(generation, 9)
                self.assertEqual(legacy_owner, "same-row")
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_interrupted_v2_rename_is_recovered_without_losing_rows(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v2-recover-") as root:
            path = Path(root) / "v1-interrupted.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('preserved','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
                # 模拟旧版迁移在首条非事务 DDL 后退出。
                conn.execute(
                    "ALTER TABLE agent_session_context "
                    "RENAME TO agent_session_context_v1"
                )
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    preserved = migrated.execute(
                        "SELECT context_type,context_generation "
                        "FROM agent_session_context WHERE owner_digest='preserved'"
                    ).fetchone()
                    legacy_table = migrated.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='agent_session_context_v1'"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertEqual(preserved["context_type"], "patrol")
                self.assertEqual(int(preserved["context_generation"]), 0)
                self.assertIsNone(legacy_table)
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_interrupted_v2_copy_restarts_from_complete_legacy_table(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v2-partial-") as root:
            path = Path(root) / "v1-partial-copy.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('authoritative','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
                conn.execute(
                    "ALTER TABLE agent_session_context "
                    "RENAME TO agent_session_context_v1"
                )
                conn.execute(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL,"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "context_generation INTEGER NOT NULL DEFAULT 0,"
                    "created_at TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "id,owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES(1,'authoritative','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    owners = {
                        str(row["owner_digest"])
                        for row in migrated.execute(
                            "SELECT owner_digest FROM agent_session_context"
                        )
                    }
                    legacy_table = migrated.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='agent_session_context_v1'"
                    ).fetchone()
                self.assertEqual(owners, {"authoritative"})
                self.assertIsNone(legacy_table)
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_ambiguous_v2_double_table_state_is_rejected_without_data_loss(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v2-ambiguous-") as root:
            path = Path(root) / "v1-ambiguous.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL "
                    "CHECK(context_type IN ('patrol','download_submission')),"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('legacy-row','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
                conn.execute(
                    "ALTER TABLE agent_session_context "
                    "RENAME TO agent_session_context_v1"
                )
                conn.execute(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL,"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "context_generation INTEGER NOT NULL DEFAULT 0,"
                    "created_at TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('new-row','patrol','{}',9999999999,'2026-08-02')"
                )
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                with self.assertRaisesRegex(RuntimeError, "拒绝自动覆盖"):
                    db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    legacy_owners = conn.execute(
                        "SELECT owner_digest FROM agent_session_context_v1"
                    ).fetchall()
                    current_owners = conn.execute(
                        "SELECT owner_digest FROM agent_session_context"
                    ).fetchall()
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertEqual(legacy_owners, [("legacy-row",)])
                self.assertEqual(current_owners, [("new-row",)])
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v2_database_migrates_context_generation_and_epochs(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-v3-") as root:
            path = Path(root) / "v2.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_session_context ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL,"
                    "context_type TEXT NOT NULL,"
                    "payload TEXT NOT NULL,"
                    "expires_at REAL NOT NULL,"
                    "created_at TEXT NOT NULL"
                    ");"
                    "CREATE INDEX idx_agent_session_context_lookup "
                    "ON agent_session_context(owner_digest,context_type,expires_at,id DESC);"
                    "CREATE INDEX idx_agent_session_context_expiry "
                    "ON agent_session_context(expires_at);"
                )
                conn.execute(
                    "INSERT INTO agent_session_context("
                    "owner_digest,context_type,payload,expires_at,created_at"
                    ") VALUES('digest','patrol','{}',9999999999,'2026-08-01')"
                )
                conn.execute("PRAGMA user_version=2")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA table_info(agent_session_context)"
                        )
                    }
                    preserved = migrated.execute(
                        "SELECT context_type,context_generation "
                        "FROM agent_session_context WHERE owner_digest='digest'"
                    ).fetchone()
                    epoch_table = migrated.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name='agent_session_context_epochs'"
                    ).fetchone()
                    generation_sequence = migrated.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='agent_session_context_generation_sequence'"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("context_generation", columns)
                self.assertEqual(preserved["context_type"], "patrol")
                self.assertEqual(int(preserved["context_generation"]), 0)
                assert (epoch_table) is not None
                assert (generation_sequence) is not None
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_schema_initialization_is_idempotent(self) -> None:
        db.init_db()
        db.init_db()
        with db.get_conn() as conn:
            self.assertEqual(
                int(conn.execute("PRAGMA user_version").fetchone()[0]),
                db.SCHEMA_VERSION,
            )

    def test_builtin_recognition_lookup_does_not_lazy_create_schema(self) -> None:
        from app.modules import recognition_knowledge as knowledge

        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-recognition-readonly-") as root:
            path = Path(root) / "uninitialized.db"
            db.configure_database(path, test_mode=True)
            knowledge.reset_runtime_state_for_tests()
            try:
                self.assertTrue(knowledge.is_known("ANi", "release_group"))
                lookup_any_result = knowledge.lookup_any("Nekomoe", "release_group")
                assert lookup_any_result is not None
                self.assertEqual(
                    lookup_any_result["source"],
                    "builtin",
                )
                self.assertFalse(knowledge.is_known("NotAReleaseGroup", "release_group"))
                conn = sqlite3.connect(path)
                try:
                    tables = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                finally:
                    conn.close()
                self.assertNotIn("recognition_knowledge", tables)
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)
                knowledge.reset_runtime_state_for_tests()

    def test_v3_database_migrates_hardened_durable_organize_operation_queue(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-organize-v4-") as root:
            path = Path(root) / "v3.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE task_runs(id INTEGER PRIMARY KEY)")
                conn.execute("PRAGMA user_version=3")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    table = migrated.execute(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='organize_operation_jobs'"
                    ).fetchone()
                    indexes = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA index_list(organize_operation_jobs)"
                        )
                    }
                    columns = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA table_info(organize_operation_jobs)"
                        )
                    }
                self.assertEqual(version, db.SCHEMA_VERSION)
                assert (table) is not None
                self.assertIn("idx_organize_operation_jobs_active_dedupe", indexes)
                self.assertTrue({
                    "payload_auth", "cancel_requested", "expires_at", "purged_at"
                }.issubset(columns))
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v4_queue_migrates_existing_rows_to_v5_safely(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-organize-v5-") as root:
            path = Path(root) / "v4.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE organize_operation_jobs ("
                    "job_id TEXT PRIMARY KEY,job_kind TEXT NOT NULL,owner_digest TEXT NOT NULL,"
                    "operation TEXT NOT NULL,reference TEXT NOT NULL DEFAULT '',"
                    "payload_json TEXT NOT NULL DEFAULT '{}',dedupe_digest TEXT NOT NULL,"
                    "status TEXT NOT NULL,lease_generation INTEGER NOT NULL DEFAULT 0,"
                    "result_json TEXT NOT NULL DEFAULT '{}',error_code TEXT NOT NULL DEFAULT '',"
                    "error TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                    "started_at TEXT,finished_at TEXT);"
                    "CREATE UNIQUE INDEX idx_organize_operation_jobs_active_dedupe "
                    "ON organize_operation_jobs(dedupe_digest) "
                    "WHERE status IN ('pending','running');"
                )
                rows = [
                    ("a" * 32, "pending", "payload-pending", "1" * 64),
                    ("b" * 32, "running", "payload-running", "2" * 64),
                    ("c" * 32, "completed", "payload-completed", "3" * 64),
                ]
                for job_id, status, payload, digest in rows:
                    conn.execute(
                        "INSERT INTO organize_operation_jobs("
                        "job_id,job_kind,owner_digest,operation,reference,payload_json,"
                        "dedupe_digest,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (job_id, "agent_directory_scrape", "d" * 64, "目录刮削", "ref", payload,
                         digest, status, "2026-08-01", "2026-08-01"),
                    )
                conn.execute("PRAGMA user_version=4")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    result = {
                        str(row["job_id"]): dict(row)
                        for row in migrated.execute(
                            "SELECT * FROM organize_operation_jobs ORDER BY job_id"
                        )
                    }
                    columns = {
                        str(row["name"])
                        for row in migrated.execute("PRAGMA table_info(organize_operation_jobs)")
                    }
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertTrue({"payload_auth", "cancel_requested", "expires_at", "purged_at"}.issubset(columns))
                self.assertEqual(result["a" * 32]["status"], "cancelled")
                self.assertEqual(result["a" * 32]["payload_json"], "{}")
                self.assertEqual(result["b" * 32]["status"], "running")
                self.assertEqual(result["c" * 32]["status"], "completed")
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v5_action_history_gains_confirmation_execution_identity(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-agent-history-v6-") as root:
            path = Path(root) / "v5.db"
            conn = sqlite3.connect(path)
            try:
                conn.executescript(
                    "CREATE TABLE agent_action_history ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "owner_digest TEXT NOT NULL DEFAULT '',"
                    "tool_name TEXT NOT NULL,risk TEXT NOT NULL,status TEXT NOT NULL,"
                    "ok INTEGER NOT NULL DEFAULT 0,"
                    "mode TEXT NOT NULL DEFAULT 'confirmed_action',"
                    "summary TEXT NOT NULL,safe_details TEXT NOT NULL DEFAULT '{}',"
                    "error_code TEXT NOT NULL DEFAULT '',elapsed_ms INTEGER NOT NULL DEFAULT 0,"
                    "started_at TEXT NOT NULL,finished_at TEXT NOT NULL"
                    ");"
                )
                conn.execute(
                    "INSERT INTO agent_action_history("
                    "owner_digest,tool_name,risk,status,summary,started_at,finished_at"
                    ") VALUES(?,?,?,?,?,?,?)",
                    (
                        "a" * 64,
                        "rss.refresh_subscription",
                        "write",
                        "completed",
                        "历史记录",
                        "2026-08-01",
                        "2026-08-01",
                    ),
                )
                conn.execute("PRAGMA user_version=5")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA table_info(agent_action_history)"
                        )
                    }
                    indexes = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA index_list(agent_action_history)"
                        )
                    }
                    preserved = migrated.execute(
                        "SELECT summary,confirmation_id FROM agent_action_history"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("confirmation_id", columns)
                self.assertIn("idx_agent_action_history_confirmation", indexes)
                self.assertEqual(tuple(preserved), ("历史记录", ""))
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v6_local_media_tasks_gain_recognition_summary(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-local-media-v7-") as root:
            path = Path(root) / "v6.db"
            conn = sqlite3.connect(path)
            try:
                legacy_schema = db._SCHEMA.replace(
                    "    recognition_summary TEXT NOT NULL DEFAULT '',\n", "", 1,
                )
                conn.executescript(legacy_schema)
                conn.execute(
                    "INSERT INTO local_media_sources(id,name,local_root,created_at,updated_at) "
                    "VALUES(1,'历史来源','/downloads','2026-08-01','2026-08-01')"
                )
                conn.execute(
                    "INSERT INTO local_media_tasks("
                    "id,source_id,content_path,operation_token,created_at,updated_at"
                    ") VALUES(1,1,'/downloads/Show.S01E01.mkv','legacy-token',"
                    "'2026-08-01','2026-08-01')"
                )
                conn.execute("PRAGMA user_version=6")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in migrated.execute("PRAGMA table_info(local_media_tasks)")
                    }
                    preserved = migrated.execute(
                        "SELECT content_path,recognition_summary FROM local_media_tasks WHERE id=1"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("recognition_summary", columns)
                self.assertEqual(tuple(preserved), ("/downloads/Show.S01E01.mkv", ""))
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v7_local_library_targets_gain_server_path(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-local-media-v8-") as root:
            path = Path(root) / "v7.db"
            conn = sqlite3.connect(path)
            try:
                legacy_schema = db._SCHEMA.replace(
                    "    server_path TEXT NOT NULL DEFAULT '',\n", "", 1,
                )
                conn.executescript(legacy_schema)
                conn.execute(
                    "INSERT INTO local_media_sources(id,name,local_root,created_at,updated_at) "
                    "VALUES(1,'历史来源','/downloads','2026-08-01','2026-08-01')"
                )
                conn.execute(
                    "INSERT INTO local_library_targets("
                    "id,source_id,category,path,provider,library_id,library_name,created_at,updated_at"
                    ") VALUES(1,1,'anime','/media/library/动漫','jellyfin','anime','动漫',"
                    "'2026-08-01','2026-08-01')"
                )
                conn.execute("PRAGMA user_version=7")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in migrated.execute("PRAGMA table_info(local_library_targets)")
                    }
                    preserved = migrated.execute(
                        "SELECT path,server_path FROM local_library_targets WHERE id=1"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("server_path", columns)
                self.assertEqual(tuple(preserved), ("/media/library/动漫", ""))
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_v8_media_proxy_instances_gain_trusted_forwarder_config(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-proxy-v9-") as root:
            path = Path(root) / "v8.db"
            conn = sqlite3.connect(path)
            try:
                legacy_schema = db._SCHEMA.replace(
                    "    trust_forwarded_headers INTEGER NOT NULL DEFAULT 0,\n",
                    "",
                    1,
                ).replace(
                    "    trusted_proxy_cidrs_json TEXT NOT NULL DEFAULT '[]',\n",
                    "",
                    1,
                )
                conn.executescript(legacy_schema)
                conn.execute(
                    "INSERT INTO media_proxy_instances("
                    "id,name,server_type,config_source,upstream_url,api_key,"
                    "listen_host,listen_port,local_root,enabled,status,last_error,"
                    "created_at,updated_at"
                    ") VALUES(1,'历史反代','jellyfin','custom',"
                    "'http://127.0.0.1:8096','','127.0.0.1',18096,'',1,"
                    "'stopped','','2026-08-01','2026-08-01')"
                )
                conn.execute("PRAGMA user_version=8")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as migrated:
                    version = int(migrated.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in migrated.execute(
                            "PRAGMA table_info(media_proxy_instances)"
                        )
                    }
                    preserved = migrated.execute(
                        "SELECT name,trust_forwarded_headers,trusted_proxy_cidrs_json "
                        "FROM media_proxy_instances WHERE id=1"
                    ).fetchone()
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("trust_forwarded_headers", columns)
                self.assertIn("trusted_proxy_cidrs_json", columns)
                self.assertEqual(tuple(preserved), ("历史反代", 0, "[]"))
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_precreated_empty_database_is_treated_as_fresh_install(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-empty-") as root:
            path = Path(root) / "empty.db"
            path.touch()
            db.configure_database(path, test_mode=True)
            try:
                with (
                    mock.patch.object(db, "_test_mode_enabled", return_value=False),
                    mock.patch("app.modules.backup.create_backup") as backup,
                ):
                    db.init_db()
                with db.get_conn() as conn:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(version, db.SCHEMA_VERSION)
                backup.assert_not_called()
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_unversioned_legacy_backup_failure_stops_before_baseline_changes(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-v0-backup-failure-") as root:
            path = Path(root) / "legacy.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute(
                    "CREATE TABLE legacy_data(id INTEGER PRIMARY KEY,value TEXT NOT NULL)"
                )
                conn.execute("INSERT INTO legacy_data(id,value) VALUES(1,'preserved')")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            backup = mock.Mock(side_effect=BackupError("injected backup failure"))
            try:
                with (
                    mock.patch.object(db, "_test_mode_enabled", return_value=False),
                    mock.patch("app.modules.backup.create_backup", backup),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "数据库迁移前备份失败",
                    ):
                        db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    tables = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    value = str(
                        conn.execute("SELECT value FROM legacy_data WHERE id=1").fetchone()[0]
                    )
                finally:
                    conn.close()
                self.assertEqual(version, 0)
                self.assertEqual(tables, {"legacy_data"})
                self.assertEqual(value, "preserved")
                backup.assert_called_once()
                self.assertEqual(
                    backup.call_args.kwargs["reason"],
                    f"pre-migration-0-to-{db.SCHEMA_VERSION}",
                )
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_unversioned_legacy_database_is_safely_baselined_to_v1(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-v1-") as root:
            path = Path(root) / "legacy.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE legacy_data(id INTEGER PRIMARY KEY)")
                # 模拟历史开发库中存在缺少部分字段的表
                conn.execute(
                    "CREATE TABLE agent_action_history ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "tool_name TEXT NOT NULL, "
                    "risk TEXT NOT NULL, "
                    "status TEXT NOT NULL, "
                    "ok INTEGER NOT NULL DEFAULT 1, "
                    "mode TEXT NOT NULL, "
                    "summary TEXT NOT NULL, "
                    "safe_details TEXT NOT NULL DEFAULT '', "
                    "error_code TEXT NOT NULL DEFAULT '', "
                    "elapsed_ms INTEGER NOT NULL DEFAULT 0, "
                    "started_at TEXT NOT NULL, "
                    "finished_at TEXT NOT NULL"
                    ")"
                )
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as conn:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(agent_action_history)")
                    }
                self.assertEqual(version, db.SCHEMA_VERSION)
                self.assertIn("owner_digest", cols)
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_existing_v1_playback_records_gain_nullable_session_link_without_data_loss(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-playback-session-schema-") as root:
            path = Path(root) / "v1-playback.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute(
                    "CREATE TABLE media_proxy_playback_records ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "instance_id INTEGER NOT NULL,"
                    "route_class TEXT NOT NULL,"
                    "method TEXT NOT NULL,"
                    "status_code INTEGER NOT NULL DEFAULT 0,"
                    "source TEXT NOT NULL DEFAULT 'upstream',"
                    "cache_hit INTEGER NOT NULL DEFAULT 0,"
                    "upstream_latency_ms INTEGER NOT NULL DEFAULT 0,"
                    "total_latency_ms INTEGER NOT NULL DEFAULT 0,"
                    "failure_stage TEXT DEFAULT '',"
                    "error TEXT DEFAULT '',"
                    "created_at TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "INSERT INTO media_proxy_playback_records("
                    "instance_id,route_class,method,status_code,source,created_at"
                    ") VALUES(7,'stream','GET',206,'upstream',datetime('now','localtime'))"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as conn:
                    columns = {
                        str(row["name"])
                        for row in conn.execute(
                            "PRAGMA table_info(media_proxy_playback_records)"
                        )
                    }
                    row = conn.execute(
                        "SELECT session_id FROM media_proxy_playback_records WHERE id=1"
                    ).fetchone()
                    session_table = conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name='media_proxy_playback_sessions'"
                    ).fetchone()
                self.assertIn("session_id", columns)
                self.assertIsNone(row["session_id"])
                assert (session_table) is not None
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_existing_v1_playback_sessions_gain_media_name_without_data_loss(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-playback-name-schema-") as root:
            path = Path(root) / "v1-playback-name.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute(
                    "CREATE TABLE media_proxy_playback_sessions ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "instance_id INTEGER NOT NULL,"
                    "session_key TEXT NOT NULL,"
                    "media_item_id TEXT NOT NULL DEFAULT '',"
                    "media_source_id TEXT NOT NULL DEFAULT '',"
                    "guangya_file_id TEXT NOT NULL DEFAULT '',"
                    "request_count INTEGER NOT NULL DEFAULT 0,"
                    "success_count INTEGER NOT NULL DEFAULT 0,"
                    "error_count INTEGER NOT NULL DEFAULT 0,"
                    "cache_hit_count INTEGER NOT NULL DEFAULT 0,"
                    "cache_miss_count INTEGER NOT NULL DEFAULT 0,"
                    "upstream_latency_ms_total INTEGER NOT NULL DEFAULT 0,"
                    "total_latency_ms_total INTEGER NOT NULL DEFAULT 0,"
                    "max_total_latency_ms INTEGER NOT NULL DEFAULT 0,"
                    "last_route_class TEXT NOT NULL DEFAULT '',"
                    "last_source TEXT NOT NULL DEFAULT 'unknown',"
                    "last_status_code INTEGER NOT NULL DEFAULT 0,"
                    "last_failure_stage TEXT NOT NULL DEFAULT '',"
                    "last_error TEXT NOT NULL DEFAULT '',"
                    "started_at TEXT NOT NULL,"
                    "last_request_at TEXT NOT NULL,"
                    "UNIQUE(instance_id, session_key)"
                    ")"
                )
                conn.execute(
                    "CREATE TABLE media_proxy_playback_records ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "instance_id INTEGER NOT NULL,"
                    "session_id INTEGER,"
                    "route_class TEXT NOT NULL,"
                    "method TEXT NOT NULL,"
                    "status_code INTEGER NOT NULL DEFAULT 0,"
                    "source TEXT NOT NULL DEFAULT 'upstream',"
                    "cache_hit INTEGER NOT NULL DEFAULT 0,"
                    "upstream_latency_ms INTEGER NOT NULL DEFAULT 0,"
                    "total_latency_ms INTEGER NOT NULL DEFAULT 0,"
                    "failure_stage TEXT DEFAULT '',"
                    "error TEXT DEFAULT '',"
                    "created_at TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "INSERT INTO media_proxy_playback_sessions("
                    "instance_id,session_key,media_item_id,request_count,"
                    "started_at,last_request_at"
                    ") VALUES(7,'legacy-session','legacy-item',1,"
                    "datetime('now','localtime'),datetime('now','localtime'))"
                )
                conn.execute(
                    "INSERT INTO media_proxy_playback_records("
                    "instance_id,session_id,route_class,method,status_code,source,created_at"
                    ") VALUES(7,1,'stream','GET',206,'upstream',datetime('now','localtime'))"
                )
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                db.init_db()
                with db.get_conn() as conn:
                    columns = {
                        str(row["name"])
                        for row in conn.execute(
                            "PRAGMA table_info(media_proxy_playback_sessions)"
                        )
                    }
                    media_name = conn.execute(
                        "SELECT media_name FROM media_proxy_playback_sessions WHERE id=1"
                    ).fetchone()["media_name"]
                sessions = media_proxy_repo.list_media_proxy_playback_sessions(instance_id=7)
                self.assertIn("media_name", columns)
                self.assertEqual(media_name, "")
                self.assertEqual(sessions["total"], 1)
                self.assertEqual(sessions["items"][0]["media_item_id"], "legacy-item")
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_registered_future_migration_advances_schema_version(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        previous_migrations = dict(database_migrations._SCHEMA_MIGRATIONS)
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-upgrade-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE v1_data(id INTEGER PRIMARY KEY)")
                conn.execute("PRAGMA user_version=1")
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)

            def migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
                conn.execute("ALTER TABLE v1_data ADD COLUMN label TEXT NOT NULL DEFAULT ''")

            try:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS[1] = migrate_v1_to_v2
                with mock.patch.object(db, "SCHEMA_VERSION", 2):
                    db.init_db()
                with db.get_conn() as conn:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row["name"])
                        for row in conn.execute("PRAGMA table_info(v1_data)")
                    }
                self.assertEqual(version, 2)
                self.assertIn("label", columns)
            finally:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS.update(previous_migrations)
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_failed_future_migration_rolls_back_schema_data_and_version(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        previous_migrations = dict(database_migrations._SCHEMA_MIGRATIONS)
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-upgrade-rollback-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE v1_data(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("INSERT INTO v1_data(id,value) VALUES(1,'before')")
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)

            def fail_mid_migration(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "ALTER TABLE v1_data ADD COLUMN label TEXT NOT NULL DEFAULT ''"
                )
                conn.execute("UPDATE v1_data SET value='after',label='partial'")
                raise sqlite3.OperationalError("injected migration failure")

            try:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS[1] = fail_mid_migration
                with mock.patch.object(db, "SCHEMA_VERSION", 2):
                    with self.assertRaisesRegex(
                        sqlite3.OperationalError,
                        "injected migration failure",
                    ):
                        db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row[1])
                        for row in conn.execute("PRAGMA table_info(v1_data)")
                    }
                    value = str(
                        conn.execute("SELECT value FROM v1_data WHERE id=1").fetchone()[0]
                    )
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertEqual(columns, {"id", "value"})
                self.assertEqual(value, "before")
            finally:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS.update(previous_migrations)
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_failed_later_migration_rolls_back_entire_upgrade_chain(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        previous_migrations = dict(database_migrations._SCHEMA_MIGRATIONS)
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-chain-rollback-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE v1_data(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("INSERT INTO v1_data(id,value) VALUES(1,'before')")
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)

            def migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "ALTER TABLE v1_data ADD COLUMN v2_label TEXT NOT NULL DEFAULT ''"
                )

            def fail_v2_to_v3(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "ALTER TABLE v1_data ADD COLUMN v3_label TEXT NOT NULL DEFAULT ''"
                )
                conn.execute("UPDATE v1_data SET value='partial-v3'")
                raise sqlite3.OperationalError("injected second migration failure")

            try:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS.update({1: migrate_v1_to_v2, 2: fail_v2_to_v3})
                with mock.patch.object(db, "SCHEMA_VERSION", 3):
                    with self.assertRaisesRegex(
                        sqlite3.OperationalError,
                        "injected second migration failure",
                    ):
                        db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row[1])
                        for row in conn.execute("PRAGMA table_info(v1_data)")
                    }
                    value = str(
                        conn.execute("SELECT value FROM v1_data WHERE id=1").fetchone()[0]
                    )
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertEqual(columns, {"id", "value"})
                self.assertEqual(value, "before")
            finally:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS.update(previous_migrations)
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_keyboard_interrupt_rolls_back_schema_step(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        previous_migrations = dict(database_migrations._SCHEMA_MIGRATIONS)
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-interrupt-") as root:
            path = Path(root) / "v1.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE v1_data(id INTEGER PRIMARY KEY)")
                conn.execute("PRAGMA user_version=1")
                conn.commit()
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)

            def interrupt_migration(conn: sqlite3.Connection) -> None:
                conn.execute("ALTER TABLE v1_data ADD COLUMN partial TEXT")
                raise KeyboardInterrupt()

            try:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS[1] = interrupt_migration
                with mock.patch.object(db, "SCHEMA_VERSION", 2):
                    with self.assertRaises(KeyboardInterrupt):
                        db.init_db()
                conn = sqlite3.connect(path)
                try:
                    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    columns = {
                        str(row[1])
                        for row in conn.execute("PRAGMA table_info(v1_data)")
                    }
                finally:
                    conn.close()
                self.assertEqual(version, 1)
                self.assertEqual(columns, {"id"})
            finally:
                database_migrations._SCHEMA_MIGRATIONS.clear()
                database_migrations._SCHEMA_MIGRATIONS.update(previous_migrations)
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_newer_database_is_rejected(self) -> None:
        previous_path = db.DB_PATH
        previous_test_mode = bool(getattr(db, "_configured_test_mode", False))
        with tempfile.TemporaryDirectory(prefix="mediaflux-schema-newer-") as root:
            path = Path(root) / "newer.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
            finally:
                conn.close()
            db.configure_database(path, test_mode=True)
            try:
                with self.assertRaisesRegex(RuntimeError, "拒绝降级启动"):
                    db.init_db()
            finally:
                db.configure_database(previous_path, test_mode=previous_test_mode)

    def test_schema_script_failure_rolls_back_every_completed_statement(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                db._run_schema_savepoint(
                    conn,
                    operation=lambda connection: db._execute_schema_script(
                        connection,
                        "CREATE TABLE transient_table(id INTEGER);\n"
                        "CREATE TABLE broken_table(\n",
                    ),
                )
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transient_table'"
            ).fetchone()
            self.assertIsNone(exists)
        finally:
            conn.close()
