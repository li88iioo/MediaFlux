"""统一整理入口与光鸭/本地只读日志时间线契约。"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.repositories import local_media as local_media_repo
from app.main import create_app
from tests.support import InitializedWebTestCase, preserve_web_auth_config


class UnifiedOrganizeWorkbenchTests(InitializedWebTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM local_media_task_items")
            conn.execute("DELETE FROM local_media_tasks")
            conn.execute("DELETE FROM local_media_sources")
            conn.execute("DELETE FROM organize_log")
        self.client = TestClient(create_app(start_background=False))
        login = self.client.get("/login")
        search_result = re.search(r'name="csrf_token"\s+value="([^"]+)"', login.text)
        assert search_result is not None
        token = search_result.group(1)
        response = self.client.post(
            "/login",
            data={"username": "admin", "password": "123456", "csrf_token": token},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)

    def tearDown(self) -> None:
        self.client.close()

    def _seed_timeline(self) -> tuple[int, int]:
        guangya_id = db.add_organize_log(
            "guangya", "1/Anime", "动漫/Anime/Season 01/Anime.S01E01.mkv",
            "cloud-file", "skipped", "100",
            original_parent_id="1", original_name="Anime.E01.mkv",
            current_parent_id="1", current_name="Anime.E01.mkv",
            media_type="tv", title="Anime", error="目标已存在",
        )
        source_id = local_media_repo.create_local_media_source(
            name="qB 动漫", qb_profile="", qb_path_prefix="",
            local_root="/downloads/anime", owner="admin",
        )
        local_id, _created = local_media_repo.admit_local_media_task(
            source_id, "", "/downloads/anime/Local.Show.S01E01.mkv",
            owner="admin", trigger="manual",
        )
        local_media_repo.add_local_media_task_item(
            local_id, "/downloads/anime/Local.Show.S01E01.mkv",
            "/media/anime/Local Show/Season 01/Local.Show.S01E01.mkv",
            role="video", owner="admin",
        )
        local_media_repo.update_local_media_task(
            local_id, owner="admin", status="failed", title="Local Show",
            media_type="tv", tmdb_id="200", error="目标目录不可写",
        )
        return guangya_id, local_id

    def test_timeline_clamps_last_page_and_keeps_counts_with_rows_during_completion(self):
        _, first = self._seed_timeline()
        source = local_media_repo.create_local_media_source("页边界", "", "", "/local/window")
        last, _ = local_media_repo.admit_local_media_task(source, "", "/local/window/a.mkv", trigger="scan")
        assert local_media_repo.claim_local_media_task(last)
        assert local_media_repo.update_local_media_task(last, status="refreshing", title="页边界")
        assert local_media_repo.update_local_media_task(first, status="refreshing", title="页边界")
        path = "/api/logs/organize/timeline"
        params = {"origin": "local", "status": "processing", "q": "页边界", "page": 2, "page_size": 1}
        baseline = self.client.get(path, params=params).json()
        self.assertEqual((baseline["total"], baseline["page"], baseline["pages"]), (2, 2, 2))
        leaf = baseline["items"][0]["id"]
        original_connect = db._connect
        written = []

        def connect():
            conn = original_connect()

            def interleave(sql):
                if "WITH timeline AS" in sql and "ORDER BY updated_at DESC" in sql and not written:
                    written.append(local_media_repo.update_local_media_task(
                        leaf, status="completed", completed_at=db.now(),
                    ))

            conn.set_trace_callback(interleave)
            return conn

        with patch.object(db, "_connect", side_effect=connect):
            response = self.client.get(path, params=params)
        self.assertEqual(written, [True])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), baseline)

        after = self.client.get(path, params=params).json()
        self.assertEqual((after["total"], after["page"], after["pages"]), (1, 1, 1))
        survivor = last if leaf == first else first
        self.assertEqual([item["id"] for item in after["items"]], [survivor])
        assert local_media_repo.update_local_media_task(survivor, status="completed", completed_at=db.now())
        empty = self.client.get(path, params=params).json()
        self.assertEqual(empty, {"total": 0, "items": [], "page": 1, "pages": 0, "page_size": 1})

    def test_duplicate_recycling_setting_defaults_on_and_round_trips_to_execution_rules(self):
        from app import config
        from app.modules.organize_rules import OrganizeRules

        key = "GY_ORGANIZE_RECYCLE_DUPLICATES_ENABLED"
        self.assertNotIn(key, config.all_items())
        self.assertEqual(self.client.get("/api/config").json()[key], "1")
        self.assertTrue(OrganizeRules.from_config().recycle_duplicates_enabled)
        page = self.client.get("/organize-rules")
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text)
        assert token is not None
        for value in ("0", "", "1"):
            with self.subTest(value=value):
                response = self.client.post(
                    "/api/config", json={key: value}, headers={"X-CSRF-Token": token.group(1)},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["success"], response.text)
                config.reload_after_restore()
                self.assertEqual(config.read_env_snapshot(config.ENV_FILE)[1][key], value)
                self.assertEqual(self.client.get("/api/config").json()[key], value)
                self.assertEqual(OrganizeRules.from_config().recycle_duplicates_enabled, value == "1")

    def test_metatube_panel_defaults_collapsed_and_tracks_switch_state(self):
        rules = self.client.get("/organize-rules")
        self.assertEqual(rules.status_code, 200)
        html = rules.text + Path("app/static/js/organize.js").read_text(encoding="utf-8")
        self.assertIn('id="organizeConfigForm"', html)
        self.assertIn('onsubmit="return false;" novalidate', html)
        self.assertIn('id="r_nsfw_token"', html)
        self.assertIn('type="password"', html)
        self.assertIn('id="nsfwProviderPanel"', html)
        self.assertIn('class="nsfw-provider-panel is-disabled is-collapsed"', html)
        self.assertIn('id="saveOrganizeConfigBtn" disabled aria-busy="true"', html)
        self.assertIn('id="nsfwProviderDisclosure" aria-expanded="false"', html)
        self.assertIn('id="nsfwProviderBody" hidden', html)
        self.assertIn("function setNsfwPanelExpanded", html)
        self.assertIn("syncNsfwPanel({collapseWhenDisabled:true", html)
        self.assertIn('id="nsfwSourceIds"', html)
        self.assertIn('id="nsfwSourceOptions"', html)
        self.assertIn("已启用 · ${nsfwSourceIds.length} 源", html)
        self.assertIn("已启用 · 待分配", html)
        self.assertIn("未选中的普通来源不会调用 MetaTube", html)
        self.assertIn("focusEndpoint:bool('r_nsfw')", html)
        self.assertIn("function finishConfigLoad(success)", html)
        self.assertIn("if(!configReady)return", html)
        self.assertIn("const serial=++statusRequestSerial", html)
        self.assertIn("if(serial!==statusRequestSerial)return {ok:true,stale:true}", html)
        self.assertIn("renderStatus(data)", html)
        self.assertIn("if(organizeActionBusy)return", html)

    def test_execute_page_server_renders_saved_directories_before_config_recheck(self):
        from unittest.mock import patch

        values = {
            "GY_ORGANIZE_SOURCE_DIRS": '[{"id":"11","name":"电视剧"},{"id":"22","name":"动漫"}]',
            "GY_ORGANIZE_TARGET_DIR": "99",
            "GY_ORGANIZE_TARGET_DIR_NAME": "整理",
        }
        with patch("app.routes.pages.config.get", side_effect=preserve_web_auth_config(lambda key, default="": values.get(key, default))):
            organize = self.client.get("/organize")

        self.assertEqual(organize.status_code, 200)
        self.assertIn('class="organize-workspace is-config-loading"', organize.text)
        self.assertIn('aria-busy="true"', organize.text)
        self.assertIn('(支持多选 · 已选 2 项)', organize.text)
        self.assertIn('电视剧 (ID: 11)', organize.text)
        self.assertIn('动漫 (ID: 22)', organize.text)
        self.assertIn('整理 (ID: 99)', organize.text)
        self.assertNotIn('(支持多选 · 已选 0 项)', organize.text)
        self.assertNotIn('organize-source-skeleton-row', organize.text)
        self.assertIn('id="addOrganizeSourceBtn" disabled', organize.text)
        self.assertIn('id="pickOrganizeTargetBtn" disabled', organize.text)
        self.assertIn('id="previewBtn" disabled', organize.text)
        self.assertIn('id="runOrganizeBtn" disabled', organize.text)

        script = Path("app/static/js/organize.js").read_text(encoding="utf-8")
        self.assertIn("workspace.classList.remove('is-config-loading')", script)
        self.assertIn("workspace.setAttribute('aria-busy','false')", script)
        self.assertNotIn("MIN_EXECUTE_CONFIG_SKELETON_MS", script)

    def test_metatube_enabled_state_is_server_rendered_without_expand_shift(self):
        from unittest.mock import patch

        def enabled_for_nsfw(key, default=False):
            return True if key == "GY_ORGANIZE_NSFW_ENABLED" else default

        with patch("app.routes.pages.config.get_bool", side_effect=enabled_for_nsfw):
            rules = self.client.get("/organize-rules")
        self.assertEqual(rules.status_code, 200)
        self.assertIn('class="nsfw-provider-panel" id="nsfwProviderPanel"', rules.text)
        self.assertIn('id="nsfwProviderDisclosure" aria-expanded="true"', rules.text)
        self.assertNotIn('id="nsfwProviderBody" hidden', rules.text)
        self.assertIn('aria-label="启用 MetaTube 番号识别" checked', rules.text)

    def test_navigation_separates_cloud_execution_shared_rules_and_local_media(self):
        organize = self.client.get("/organize")
        rules = self.client.get("/organize-rules")
        local = self.client.get("/local-media")
        self.assertEqual(organize.status_code, 200)
        self.assertEqual(rules.status_code, 200)
        self.assertEqual(local.status_code, 200)
        self.assertNotIn('class="organize-source-switch"', organize.text + local.text)
        self.assertIn('id="organizeSourceDirs"', organize.text)
        self.assertIn('data-extension-value="mkv"', rules.text)
        self.assertIn('data-extension-value="nfo"', rules.text)
        self.assertNotIn('data-key="GY_ORGANIZE_REGION_SPLIT"', organize.text)
        self.assertIn('data-key="GY_ORGANIZE_REGION_SPLIT"', rules.text)
        self.assertNotIn('data-key="MEDIA_MOVIE_TEMPLATE"', rules.text)
        self.assertNotIn('data-key="GY_ORGANIZE_RENAME"', rules.text)
        self.assertNotIn('data-key="GY_ORGANIZE_MEDIAINFO"', rules.text)
        self.assertNotIn('data-key="GY_ORGANIZE_MEDIA_PROBE_ENABLED"', rules.text)
        self.assertIn('data-key="ORGANIZE_DOUBAN_HINTS_ENABLED"', rules.text)
        self.assertIn('data-key="ORGANIZE_BANGUMI_HINTS_ENABLED"', rules.text)
        self.assertIn("普通 TMDB 失败后使用豆瓣标题与年份重试", rules.text)
        self.assertNotIn('id="runOrganizeBtn"', rules.text)
        self.assertIn('class="organize-page organize-rules-page persistent-savebar-page compact-workspace-page"', rules.text)
        self.assertIn('<h1 class="page-title">整理规则</h1>', rules.text)
        self.assertNotIn('id="organizeRulesStep"', rules.text)
        self.assertNotIn('organize-rules-workspace-heading', rules.text)
        self.assertNotIn('id="organizeRulesTitle"', rules.text)
        self.assertLess(rules.text.index('<h1 class="page-title">整理规则</h1>'), rules.text.index('id="organizeWorkspace"'))
        self.assertIn('data-lucide="scan-search"', rules.text)
        self.assertIn('data-lucide="layers-3"', rules.text)
        self.assertIn('data-lucide="send"', rules.text)
        self.assertIn('organize-rules-nav-card', rules.text)
        self.assertLess(rules.text.index('organize-rules-nav-card'), rules.text.index('class="card card-pad organize-config-card"'))
        self.assertIn('data-panel-step="STEP 02 / MATCHING &amp; NAMING"', rules.text)
        self.assertIn('data-panel-step="STEP 03 / ARCHIVE POLICY"', rules.text)
        self.assertIn('data-panel-step="STEP 04 / DELIVERY CHAIN"', rules.text)
        self.assertNotIn('<h3>统一整理规则</h3>', rules.text)
        self.assertNotIn('class="organize-card-header"', rules.text)
        self.assertIn('class="organize-card-header"', organize.text)
        self.assertIn('id="tmdbRegexRulesModal"', rules.text)
        self.assertNotIn('id="tmdbRegexRulesModal"', organize.text)
        base = Path("app/templates/base.html").read_text(encoding="utf-8")
        self.assertIn("<span>光鸭整理</span>", base)
        self.assertIn("<span>整理规则</span>", base)
        self.assertIn("<span>本地整理</span>", base)

    def test_timeline_keeps_colliding_ids_isolated_and_filters_sources(self):
        guangya_id, local_id = self._seed_timeline()
        rows = db.list_organize_timeline(owner="admin", limit=20)
        self.assertEqual({row["origin"] for row in rows}, {"guangya", "local"})
        self.assertEqual(db.count_organize_timeline(owner="admin"), 2)
        self.assertEqual(db.count_organize_timeline(owner="admin", origin="guangya"), 1)
        self.assertEqual(db.count_organize_timeline(owner="admin", origin="local"), 1)
        self.assertEqual(db.count_organize_timeline(owner="admin", status="failed"), 1)
        self.assertEqual(db.count_organize_timeline(owner="admin", status="skipped"), 1)

        response = self.client.get("/api/logs/organize/timeline")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        items = payload["items"]
        self.assertEqual(payload["total"], 2)
        self.assertEqual({item["record_key"] for item in items}, {
            f"guangya:{guangya_id}", f"local:{local_id}",
        })
        local_item = next(item for item in items if item["origin"] == "local")
        cloud_item = next(item for item in items if item["origin"] == "guangya")
        self.assertFalse(local_item["actions"]["detail"])
        self.assertFalse(local_item["actions"]["batch"])
        self.assertIn("/media/anime/Local Show/Season 01", local_item["new_path"])
        self.assertTrue(cloud_item["actions"]["detail"])
        self.assertTrue(cloud_item["actions"]["batch"])

        filtered = self.client.get(
            "/api/logs/organize/timeline",
            params={"origin": "local", "status": "failed", "q": "qB 动漫"},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["total"], 1)
        self.assertEqual(filtered.json()["items"][0]["record_key"], f"local:{local_id}")

    def test_dashboard_issue_filter_matches_count_and_excludes_deleted_or_local_history(self):
        self._seed_timeline()  # 额外本地失败不能计入光鸭看板入口。
        statuses = ("failed", "interrupted", "partial_failed", "revert_failed")
        expected = set()
        for index in range(23):
            expected.add(db.add_organize_log("光鸭", "/incoming", "/library", f"issue-{index}", statuses[index % 4]))
        deleted = db.add_organize_log("光鸭", "/incoming", "", "deleted-item", "deleted")
        db.add_organize_log("光鸭", "/incoming", "", "manual-item", "manual")
        response = self.client.get("/api/logs/organize/timeline", params={"origin": "guangya", "status": "issues", "page_size": 100})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total"], 23)
        self.assertEqual({row["id"] for row in data["items"]}, expected)
        self.assertTrue(all(row["origin"] == "guangya" for row in data["items"]))
        self.assertEqual(db.get_dashboard_automation_summary()["organize_issues"], data["total"])
        self.assertEqual(expected, {row["id"] for row in db.list_organize_timeline(origin="guangya", status="failed", limit=100)})
        recycled = self.client.get("/api/logs/organize/timeline", params={"status": "deleted"})
        self.assertEqual(recycled.status_code, 200, recycled.text)
        self.assertEqual(recycled.json()["total"], 1)
        self.assertEqual([(row["id"], row["status"], row["raw_status"]) for row in recycled.json()["items"]],
                         [(deleted, "deleted", "deleted")])
        overview = self.client.get("/api/logs/overview").json()["timeline"]
        self.assertEqual((overview["failed"], overview["deleted"], overview["success"]), (24, 1, 0))

    def test_log_deep_link_renders_supported_filters_before_scripts(self):
        from bs4 import BeautifulSoup

        for origin, status, expected in (
            ('guangya', 'issues', ('guangya', 'issues')),
            ('guangya', 'deleted', ('guangya', 'deleted')),
            ('local', 'manual', ('local', 'manual')),
            ('unknown', '<script>', ('all', '')),
            ('', '', ('all', '')),
        ):
            with self.subTest(origin=origin, status=status):
                page = self.client.get('/logs', params={'origin': origin, 'status': status})
                self.assertEqual(page.status_code, 200)
                html = BeautifulSoup(page.text, 'html.parser')
                selected = []
                for field in ('orgOrigin', 'orgStatus'):
                    option = html.select_one(f'#{field} option[selected]') or html.select_one(f'#{field} option')
                    assert option is not None
                    selected.append(option['value'])
                self.assertEqual(tuple(selected), expected)

    def test_guangya_manual_record_is_not_counted_as_skipped(self):
        log_id = db.add_organize_log(
            "guangya", "下载/待确认电影", "", "manual-file", "manual", "",
            original_parent_id="parent", original_name="Pending.Movie.mkv",
            current_parent_id="parent", current_name="Pending.Movie.mkv",
            media_type="movie", title="待确认电影", error="需要人工确认",
            legacy_incomplete=False,
        )

        counts = db.count_organize_timeline_by_status(owner="admin")
        self.assertEqual(counts["manual"], 1)
        self.assertEqual(counts["skipped"], 0)
        self.assertEqual(counts["failed"], 0)
        response = self.client.get(
            "/api/logs/organize/timeline", params={"status": "manual"},
        )
        self.assertEqual(response.status_code, 200)
        item = response.json()["items"][0]
        self.assertEqual(item["record_key"], f"guangya:{log_id}")
        self.assertEqual(item["status"], "manual")
        self.assertTrue(item["actions"]["detail"])
        # 未识别记录可进入批量纠偏；能否写入仍由媒体组快照预检决定。
        self.assertTrue(item["actions"]["batch"])

    def test_legacy_manual_skip_is_collapsed_after_later_success(self):
        pending_id = db.add_organize_log(
            "guangya", "下载/旧待确认电影", "", "legacy-manual", "skipped", "",
            original_parent_id="parent", original_name="Legacy.Movie.mkv",
            current_parent_id="parent", current_name="Legacy.Movie.mkv",
            media_type="movie", title="旧待确认电影", error="TMDB 匹配结果需人工确认",
            legacy_incomplete=False,
        )
        success_id = db.add_organize_log(
            "guangya", "下载/旧待确认电影",
            "电影/旧待确认电影 (2026) {tmdb-9}/Legacy.Movie.mkv",
            "legacy-manual", "success", "9",
            original_parent_id="parent", original_name="Legacy.Movie.mkv",
            current_parent_id="target", current_name="Legacy.Movie.mkv",
            target_parent_id="target", media_type="movie", title="旧待确认电影",
            legacy_incomplete=False,
        )

        rows = db.list_organize_timeline(owner="admin", origin="guangya", limit=20)
        self.assertNotIn(pending_id, [int(row["id"]) for row in rows])
        self.assertEqual([int(row["id"]) for row in rows], [success_id])
        counts = db.count_organize_timeline_by_status(owner="admin")
        self.assertEqual(counts["success"], 1)
        self.assertEqual(counts["manual"], 0)
        self.assertEqual(counts["skipped"], 0)

    def test_timeline_rejects_unknown_filters_and_page_uses_read_only_endpoint(self):
        self.assertEqual(
            self.client.get("/api/logs/organize/timeline", params={"origin": "other"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/logs/organize/timeline", params={"status": "unknown"}).status_code,
            400,
        )
        page = self.client.get("/logs")
        source = page.text + Path("app/static/js/logs.js").read_text(encoding="utf-8")
        self.assertIn('id="orgOrigin"', source)
        self.assertIn("/api/logs/organize/timeline", source)
        self.assertIn("已选 ${count} 条光鸭记录", source)
        self.assertIn("function _attr(v)", source)
        self.assertIn("requestSerial!==organizeRequestSerial", source)
        self.assertNotIn('title="${_esc(r.source_label)}"', source)


if __name__ == "__main__":
    import unittest
    unittest.main()
