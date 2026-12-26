import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database as db
from app.clients.guangya import GuangYaClient
from app.modules import organize_confirmations as confirmations
from app.modules.organize import OrganizeRules
from app.repositories import organize_confirmations as repo, recognition
from app.routes import logs_api
from tests.support import assert_present, isolated_test_database

PREFIX = "/api/logs/organize"
RULES = OrganizeRules(target_dir_id="archive", notify_enabled=False, link_strm=False)


def case():
    app = FastAPI()
    app.include_router(logs_api.router)
    return TestClient(app)


def log(ident, source, parent, name):
    log_id = db.add_organize_log(
        "guangya", f"/{source}/{parent}", "", ident, "manual", "",
        source_dir_id=source, original_parent_id=parent, original_name=name,
        current_parent_id=parent, current_name=name,
    )
    db.add_organize_log_items(log_id, [{
        "file_id": ident, "role": "video", "status": "manual",
        "original_parent_id": parent, "current_parent_id": parent,
        "original_name": name, "current_name": name, "size": 800_000_000,
    }])
    return log_id


def card(ident, source, parent, name, *, candidate="11", alternate="", size=800_000_000):
    group = {
        "identity": "Fictional Series", "source_dir_id": source, "source_parent_id": parent,
        "directory": f"/{source}/{parent}", "reason": "低置信度",
        "files": [{"file_id": ident, "name": name, "parent_id": parent,
                   "size": size, "season": 1, "episode": 1}],
        "candidates": [{"tmdb_id": media_id, "title": "Fictional Series", "year": "2021",
                        "provider": "tmdb", "media_type": "tv", "score": 0.7}
                       for media_id in (candidate, alternate) if media_id],
    }
    actions = confirmations.create_confirmation_actions(
        group, RULES, source_name=source, chat_id="offline", notification_suppressed=True,
    )
    return actions[0].callback_data.split(":")[1]


def log_states(ids):
    return [(assert_present(db.get_organize_log(i))["status"], db.list_organize_log_items(i)[0]["status"]) for i in ids]


def post(client, path, **payload):
    response = client.post(PREFIX + path, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def options():
    return (
        patch.object(logs_api, "require_api_login"),
        patch.object(confirmations.feature_gate, "recognition_review_enabled", return_value=False),
        patch.object(confirmations, "wake_confirmation_dispatcher"),
        patch.object(OrganizeRules, "from_config", return_value=RULES),
        patch.object(OrganizeRules, "for_source", return_value=RULES),
    )


def test_changed_candidate_rescan_only_allows_new_card(tmp_path):
    with isolated_test_database(), case() as client:
        with ExitStack() as stack:
            for context in options():
                stack.enter_context(context)
            name = "Series.S01E01.mkv"
            first = log("video", "source", "source", name)
            old = card("video", "source", "source", name, candidate="11")
            second = log("video", "source", "source", name)
            new = card("video", "source", "source", name, candidate="22")
            cloud = _offline_drive(tmp_path)
            cloud.add_file("video", name)
            cloud.files["video"]["size"] = 800_000_000
            _bind_provider(stack, cloud)
            frozen = post(client, "/confirmations/query", confirmation_ids=[old, new], status="all")
            entries = [{"confirmation_id": old, "candidate_index": 0}, {"confirmation_id": new, "candidate_index": 0}]
            rejected = client.post(PREFIX + "/confirmations/preview", json={"entries": entries})
            assert rejected.status_code == 400
            assert frozen["counts"] == {"expired": 1, "pending": 1}
            entries = entries[1:]
            preview = post(client, "/confirmations/preview", entries=entries)
            assert preview["items"][0]["candidate"]["tmdb_id"] == "22"
            submit = post(client, "/confirmations/submit", entries=entries, digest=preview["digest"])
            assert submit["accepted"] == 1
            archived = _execute(new, index=0)
            assert archived["stats"]["moved"] == 1
            assert "2020" in cloud.files["video"]["name"]
            assert log_states([first, second]) == [("confirmed", "confirmed")] * 2


@pytest.mark.parametrize("when", ["before-submit", "before-claim", "after-claim"])
def test_log_correction_cannot_overwrite_newer_manual_choice(tmp_path, when):
    from threading import Event

    from app.modules import organize_correction, organize_tasks
    from tests.test_logs_batch_correction import CANDIDATE, _add_log, _Harness

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        harness = _Harness(tmp_path)
        stack.callback(harness.close)
        manager = organize_tasks.OrganizeTaskManager()
        stack.enter_context(patch.object(manager, "_wake_download_tracker"))
        stack.enter_context(patch.object(organize_tasks, "get_organize_manager", return_value=manager))
        stack.enter_context(patch.object(logs_api, "OrganizeCorrectionService", harness.service))
        stack.enter_context(patch.object(organize_correction, "OrganizeCorrectionService", harness.service))
        stack.callback(manager.shutdown, timeout=5)

        name = "Series.S01E01.mkv"
        log_id = _add_log(harness.cloud, name, status="manual")
        file_id = assert_present(db.get_organize_log(log_id))["file_id"]
        original = harness.cloud.file_info(file_id)
        token = card(file_id, "source-config", "source", name, candidate=CANDIDATE["tmdb_id"], alternate="22",
                     size=harness.cloud.files[file_id]["size"])
        post(client, "/confirmations/selection", confirmation_id=token, candidate_index=0)
        endpoint = f"/{log_id}/reorganize"
        candidate = {**CANDIDATE, "confirmation_id": token}
        preview = post(client, f"{endpoint}/preview", **candidate)
        request = {**candidate, "operation_token": "old-choice", "expected_version": preview["version"],
                   "preview_digest": preview["preview_digest"]}

        entered, proceed = Event(), Event()
        if when == "before-claim":
            history = organize_correction.organize_history_repo
            capture = history.capture_organize_business_snapshot

            def pause(log_id):
                before = capture(log_id)
                entered.set()
                assert proceed.wait(5)
                return before

            stack.enter_context(patch.object(history, "capture_organize_business_snapshot", pause))
        if when == "after-claim":
            organizer = organize_correction.Organizer
            ensure_dir = organizer._ensure_dir_chain

            def pause_ensure(*args, **kwargs):
                entered.set()
                assert proceed.wait(5)
                return ensure_dir(*args, **kwargs)

            stack.enter_context(patch.object(organizer, "_ensure_dir_chain", pause_ensure))
        result = None
        task_id = ""
        try:
            if when != "before-submit":
                task_id = post(client, endpoint, **request)["task_id"]
                assert entered.wait(5)
            selection = client.post(PREFIX + "/confirmations/selection",
                                    json={"confirmation_id": token, "candidate_index": 1})
            if when == "before-submit":
                result = client.post(PREFIX + endpoint, json=request).status_code
        finally:
            proceed.set()
        assert manager.shutdown(timeout=5)
        row = assert_present(repo.get_organize_confirmation(token))
        if task_id:
            result = assert_present(manager.task_result(task_id))["status"]
        if when == "after-claim":
            assert (selection.status_code, result, row["status"]) == (400, "completed", "completed")
            assert "正在纠正" in selection.json()["error"]
            assert json.loads(row["review_result_json"])["candidate_index"] == 0
            assert harness.cloud.write_calls
            return
        assert selection.status_code == 200
        assert (result, row["status"], harness.cloud.write_calls) == (
            "failed" if when == "before-claim" else 409, "pending", [],
        )
        assert json.loads(row["review_result_json"])["candidate_index"] == 1
        assert log_states([log_id]) == [("manual", "manual")]
        assert harness.cloud.file_info(file_id) == original
        assert not organize_correction.organize_history_repo.list_organize_operation_steps(log_id)


@pytest.mark.parametrize("legacy", [False, True])
def test_historical_source_log_cannot_skip_current_group(legacy):
    with isolated_test_database(), case() as client:
        with ExitStack() as stack:
            for context in options():
                stack.enter_context(context)
            old = log("video", "old-source", "old-parent", "Old.Series.S01E01.mkv")
            new = log("video", "new-source", "new-parent", "New.Series.S01E01.mkv")
            new_token = card("video", "new-source", "new-parent", "New.Series.S01E01.mkv")
            if legacy:
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE organize_confirmations SET payload_json=json_remove(payload_json,'$._organize_log_ids')",
                    )
            lookup = repo.pending_confirmation_tokens_by_log([old, new])
            assert lookup == {new: new_token}
            detail = client.get(PREFIX + f"/{old}").json()
            assert detail["allowed_actions"]["skip"] is False
            assert post(client, "/batch/skip", log_ids=[old])["skipped"] == 0
            assert assert_present(repo.get_organize_confirmation(new_token))["status"] == "pending"
            assert post(client, "/batch/skip", log_ids=[new])["skipped"] == 1
            db.init_db()
            assert log_states([old, new]) == [("manual", "manual"), ("skipped", "skipped")]


def _offline_drive(tmp_path):
    from app.clients.guangya import GuangYaFile
    from tests.test_logs_batch_correction import _MemoryCloud

    class Drive(_MemoryCloud):
        def file_info(self, file_id):
            if file_id in self.directories:
                return GuangYaFile(file_id, self.directory_names[file_id], True,
                                   parent_id=self.directory_parents[file_id] or "0", updated_at=1)
            return super().file_info(file_id)

    cloud = Drive(tmp_path / "cloud")
    cloud.add_directory("source", parent_id="0")
    cloud.add_directory("archive", parent_id="0")
    return cloud


def _tmdb_detail(self, media_id, media_type, **kwargs):
    year = {"11": "2001", "22": "2020"}[str(media_id)]
    return {
        "id": media_id, "name": "Fictional Series", "original_name": "Fictional Series",
        "first_air_date": f"{year}-01-01", "original_language": "en",
        "origin_country": ["US"], "genres": [],
        "seasons": [
            {"season_number": 1, "name": "Season 1", "air_date": f"{year}-01-01", "episode_count": 12},
            {"season_number": 2, "name": "Season 2", "air_date": "2002-01-01", "episode_count": 12},
        ],
    }


def _bind_provider(stack, cloud):
    from app.modules.scraper import TMDBScraper

    stack.enter_context(patch.object(confirmations, "GuangYaClient", return_value=cloud))
    stack.enter_context(patch.object(TMDBScraper, "get_detail", _tmdb_detail))
    stack.enter_context(patch.object(TMDBScraper, "get_detail_with_credits", _tmdb_detail))


def _execute(token, *, index):
    row = assert_present(repo.claim_queued_organize_confirmation(token))
    payload = json.loads(row["payload_json"])
    return confirmations._execute_confirmation(
        token, payload, payload["candidates"][index], selected_index=index, chat_id="offline",
    )


@pytest.mark.parametrize("followup", ["retry", "skip"])
def test_web_only_multiseason_confirmation_keeps_group_after_temporary_metadata_failure(tmp_path, followup):
    from app.modules.scraper import TMDBScraper

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        rules = replace(RULES, clean_empty=False)
        stack.enter_context(patch.object(OrganizeRules, "from_config", return_value=rules))
        stack.enter_context(patch.object(OrganizeRules, "for_source", return_value=rules))
        cloud = _offline_drive(tmp_path)
        _bind_provider(stack, cloud)
        files = []
        log_ids = []
        for season in (1, 2):
            ident, name = f"s{season}", f"Fictional.Series.S{season:02}E01.mkv"
            cloud.add_file(ident, name)
            cloud.files[ident]["size"] = 800_000_000
            remote = assert_present(cloud.file_info(ident))
            files.append({"file_id": ident, "name": name, "parent_id": "source", "size": remote.size,
                          "etag": remote.etag, "season": season, "episode": 1})
            log_ids.append(log(ident, "source", "source", name))
        group = {
            "identity": "Fictional Series", "source_dir_id": "source", "source_parent_id": "source",
            "directory": "/incoming/Fictional Series", "files": files,
            "candidates": [
                {"tmdb_id": ident, "title": "Fictional Series", "year": year, "provider": "tmdb", "media_type": "tv"}
                for ident, year in (("11", "2001"), ("22", "2020"))
            ],
        }
        task_id = "web-only-multiseason"
        assert confirmations.schedule_guangya_recognition_reviews(
            {"task_id": task_id, "confirmation_groups": [group]}, rules, chat_id="offline",
        ) == 1
        listing = PREFIX + "/confirmations"
        [first] = client.get(listing, params={"task_id": task_id}).json()["items"]
        original = first["confirmation_id"]
        post(client, "/confirmations/selection", confirmation_id=original, candidate_index=0)
        post(client, "/confirmations/selection", confirmation_id=original, candidate_index=1)
        entries = [{"confirmation_id": original, "candidate_index": 1}]
        preview = post(client, "/confirmations/preview", entries=entries)
        assert preview["items"][0]["suggestion"]["candidate_index"] == 1
        assert preview["items"][0]["candidate"]["tmdb_id"] == "22"
        assert post(client, "/confirmations/submit", entries=entries, digest=preview["digest"])["accepted"] == 1

        original_files = {item["file_id"]: cloud.file_info(item["file_id"]) for item in files}
        with patch.object(TMDBScraper, "get_detail_with_credits", side_effect=TimeoutError), \
                pytest.raises(confirmations.ConfirmationRetryableError, match="TMDB 服务暂时不可用"):
            _execute(original, index=1)
        assert not cloud.write_calls
        assert {ident: cloud.file_info(ident) for ident in original_files} == original_files
        db.init_db()
        history = client.get(listing, params={"task_id": task_id, "status": "all"}).json()
        assert history["counts"] == {"pending": 1}
        [retry] = history["items"]
        retry_id = retry["confirmation_id"]
        assert retry_id != original
        assert [item["tmdb_id"] for item in retry["candidates"]] == ["22"]
        assert [(item["season"], item["episode"]) for item in retry["files"]] == [(1, 1), (2, 1)]
        assert log_states(log_ids) == [("manual", "manual")] * 2
        assert repo.pending_confirmation_tokens_by_log(log_ids) == dict.fromkeys(log_ids, retry_id)
        assert client.post(PREFIX + "/confirmations/submit", json={
            "entries": entries, "digest": preview["digest"],
        }).status_code == 400

        if followup == "skip":
            result = post(client, "/confirmations/skip", confirmation_ids=[original, retry_id])
            assert (result["skipped"], result["failed"]) == (1, 1)
            assert log_states(log_ids) == [("skipped", "skipped")] * 2
            assert not cloud.write_calls
            terminal_status, receipt = "cancelled", {"resolution": "skipped"}
        else:
            entries = [{"confirmation_id": retry_id, "candidate_index": 1}]
            preview = post(client, "/confirmations/preview", entries=entries)
            assert post(client, "/confirmations/submit", entries=entries, digest=preview["digest"])["accepted"] == 1
            _execute(retry_id, index=1)
            for item in files:
                archived = assert_present(cloud.file_info(item["file_id"]))
                assert f"S{item['season']:02}E01" in archived.name
                assert cloud.directory_names[archived.parent_id] == f"Season {item['season']}"
            assert log_states(log_ids) == [("confirmed", "confirmed")] * 2
            terminal_status, receipt = "completed", {"moved": 2}

        result = client.get(listing, params={"task_id": task_id, "status": "all"}).json()
        assert result["counts"] == {terminal_status: 1}
        [settled] = result["items"]
        assert settled["confirmation_id"] == retry_id
        assert receipt.items() <= settled["execution"].items()
        [failed_attempt] = post(client, "/confirmations/query", confirmation_ids=[original])["items"]
        assert failed_attempt["status"] == "failed" and "TMDB 服务暂时不可用" in failed_attempt["error"]
        with db.get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0] == 0


@pytest.mark.parametrize("followup", ["skip", "retry"])
def test_batch_target_collision_preserves_pending_group_for_failed_log(tmp_path, followup):
    from app.modules.organize_correction import DirectoryScrapeConflictError
    from tests.test_logs_batch_correction import CANDIDATE, _Harness, _entries, _pending_group

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        rules = replace(RULES, clean_empty=False)
        stack.enter_context(patch.object(OrganizeRules, "from_config", return_value=rules))
        stack.enter_context(patch.object(OrganizeRules, "for_source", return_value=rules))
        harness = _Harness(tmp_path)
        stack.callback(harness.close)
        with patch.object(db, "now", return_value="2026-01-01 00:00:00"):
            (first, second), _ = _pending_group(harness, 2)
        service = harness.service()
        entries = [{**entry, "confirmation_id": "pending-group"} for entry in _entries([first, second])]
        preview = service.preview_batch(entries, CANDIDATE)
        assert preview["can_execute"], preview
        target_name = preview["items"][1]["file_name"]
        first_file = assert_present(db.get_organize_log(first))["file_id"]
        second_file = assert_present(db.get_organize_log(second))["file_id"]
        rename = harness.cloud.rename

        def occupy_target_after_first_rename(file_id, name):
            rename(file_id, name)
            if file_id == first_file:
                parent = harness.cloud.files[first_file]["parent_id"]
                harness.cloud.add_file("external-collision", target_name, parent_id=parent)

        with patch.object(harness.cloud, "rename", side_effect=occupy_target_after_first_rename):
            result = service.run_batch("reorganize", entries, candidate=CANDIDATE,
                                       preview_digest=preview["preview_digest"])
        assert [item["log_id"] for item in result["completed"]] == [first]
        assert [item["log_id"] for item in result["failed"]] == [second]
        assert "同名文件" in result["failed"][0]["error"]
        first_archive = dict(assert_present(db.get_organize_log(first)))
        assert first_archive["status"] == "success"
        assert harness.cloud.files[second_file]["parent_id"] == "source"
        assert all(call[1] != second_file for call in harness.cloud.write_calls)
        assert assert_present(repo.get_organize_confirmation("pending-group"))["status"] == "pending"
        writes = len(harness.cloud.write_calls)
        with pytest.raises(DirectoryScrapeConflictError, match="原待确认组或关联日志已变化"):
            service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"])
        assert len(harness.cloud.write_calls) == writes
        db.init_db()

        if followup == "skip":
            skipped = post(client, "/batch/skip", log_ids=[second])
            assert (skipped["skipped"], skipped["failed"]) == (1, 0)
            assert log_states([second]) == [("skipped", "skipped")]
            assert len(harness.cloud.write_calls) == writes
            assert assert_present(repo.get_organize_confirmation("pending-group"))["status"] == "cancelled"
        else:
            collision = harness.cloud.files.pop("external-collision")
            Path(collision["path"]).unlink()
            retry = service.preview_reorganize(second, **CANDIDATE)
            assert retry["confirmation_id"] == "pending-group"
            assert service._execute_reorganize(second, "retry-after-collision", retry["version"], retry)["success"]
            assert all(call[1] == second_file for call in harness.cloud.write_calls[writes:])
            confirmation = assert_present(repo.get_organize_confirmation("pending-group"))
            assert confirmation["status"] == "completed"
            receipt = json.loads(confirmation["result_json"])
            assert (receipt["resolution"], receipt["organize_log_ids"]) == ("reorganized", [first, second])
            assert receipt["_downstream"]["partial"] is False
        assert dict(assert_present(db.get_organize_log(first))) == first_archive


def test_subtitle_failure_then_target_collision_keeps_original_group_receipt(tmp_path):
    from time import monotonic, sleep

    from app.modules import organize_correction, organize_tasks
    from tests.test_logs_batch_correction import (
        CANDIDATE,
        _entries,
        _Harness,
        _pending_group,
    )

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        rules = replace(RULES, clean_empty=False)
        stack.enter_context(patch.object(OrganizeRules, "from_config", return_value=rules))
        stack.enter_context(patch.object(OrganizeRules, "for_source", return_value=rules))
        harness = _Harness(tmp_path)
        stack.callback(harness.close)
        cloud = harness.cloud
        manager = organize_tasks.OrganizeTaskManager()
        stack.enter_context(patch.object(manager, "_wake_download_tracker"))
        for module in (logs_api, organize_correction):
            stack.enter_context(patch.object(module, "OrganizeCorrectionService", harness.service))
        for module in (logs_api, organize_tasks):
            stack.enter_context(patch.object(module, "get_organize_manager", return_value=manager))
        stack.callback(manager.shutdown, timeout=2)

        def receipt(accepted):
            task_id = accepted["task_id"]
            deadline = monotonic() + 5
            while monotonic() < deadline:
                task = manager.task_result(task_id)
                if task and task["status"] != "running" and manager._lock.acquire(blocking=False):
                    manager._lock.release()
                    return task
                sleep(0.01)
            pytest.fail("后台纠正没有结算")

        (failed, completed), _ = _pending_group(harness, 2)
        video = assert_present(db.get_organize_log(failed))["file_id"]
        other_video = assert_present(db.get_organize_log(completed))["file_id"]
        members = {video, "subtitle-1"}
        original = {ident: cloud.file_info(ident) for ident in members}
        neighbor_name = "Other.Series.S01E03.mkv"
        cloud.add_file("other-group", neighbor_name)
        cloud.files["other-group"]["size"] = 800_000_000
        neighbor_file = cloud.file_info("other-group")
        log("other-group", "source-config", "source", neighbor_name)
        neighbor = card("other-group", "source-config", "source", neighbor_name, candidate="22")
        neighbor_before = dict(assert_present(repo.get_organize_confirmation(neighbor)))

        entries = [{**entry, "confirmation_id": "pending-group"} for entry in _entries([completed, failed])]
        batch = {"action": "reorganize", "entries": entries, "candidate": CANDIDATE}
        preview = post(client, "/batch/preview", **batch)
        assert preview["can_execute"], preview
        cloud.fail_rename_ids.add("subtitle-1")
        partial = receipt(post(client, "/batch", **batch, preview_digest=preview["preview_digest"]))
        assert partial["status"] == "partial", partial
        assert [row["log_id"] for row in partial["result"]["completed"]] == [completed]
        assert [row["log_id"] for row in partial["result"]["failed"]] == [failed]
        assert "test rename failure: subtitle-1" in partial["result"]["failed"][0]["error"]
        assert {ident: cloud.file_info(ident) for ident in members} == original
        assert assert_present(repo.get_organize_confirmation("pending-group"))["status"] == "pending"
        archived = dict(assert_present(db.get_organize_log(completed)))

        endpoint = f"/{failed}/reorganize"
        cloud.fail_rename_ids.clear()
        retry = post(client, f"{endpoint}/preview", **CANDIDATE)
        target = cloud.files[other_video]["parent_id"]
        occupied = cloud.add_file("external-collision", retry["file_name"], parent_id=target)
        writes = list(cloud.write_calls)
        blocked = {
            **CANDIDATE, "operation_token": "retry-with-collision",
            "expected_version": retry["version"], "preview_digest": retry["preview_digest"],
        }
        assert receipt(post(client, endpoint, **blocked))["status"] == "failed"
        assert cloud.write_calls == writes
        assert occupied.is_file()
        occupied.unlink()
        cloud.files.pop("external-collision")
        db.init_db()
        assert client.post(PREFIX + endpoint, json=blocked).status_code == 409

        retry = post(client, f"{endpoint}/preview", **CANDIDATE)
        recovered = receipt(post(
            client, endpoint, **CANDIDATE, operation_token="retry-with-clear-target",
            expected_version=retry["version"], preview_digest=retry["preview_digest"],
        ))
        assert recovered["status"] == "completed", recovered
        assert {call[1] for call in cloud.write_calls[len(writes):]} == members
        assert dict(assert_present(db.get_organize_log(completed))) == archived
        assert assert_present(db.get_organize_log(failed))["tmdb_id"] == CANDIDATE["tmdb_id"]
        for item in db.list_organize_log_items(failed):
            remote = cloud.files[item["file_id"]]
            assert (item["status"], item["current_parent_id"], item["current_name"]) == (
                "success", target, remote["name"],
            )
            assert Path(remote["path"]).is_file() and remote["parent_id"] == target
        confirmed = assert_present(repo.get_organize_confirmation("pending-group"))
        assert confirmed["status"] == "completed"
        outcome = json.loads(confirmed["result_json"])
        assert (outcome["moved"], outcome["organize_log_ids"]) == (2, sorted([failed, completed]))
        assert outcome["_downstream"] == {
            "strm": "未启用", "media_refresh": "未触发", "partial": False, "error": "",
        }
        assert dict(assert_present(repo.get_organize_confirmation(neighbor))) == neighbor_before
        assert cloud.file_info("other-group") == neighbor_file


@pytest.mark.parametrize("remaining", ["empty", "unlogged-residual", "failed-member"])
def test_batch_correction_settles_every_group_of_recovered_download(tmp_path, remaining):
    from app.modules import organize_tasks
    from app.modules.organize_correction import OrganizeCorrectionService
    from app.modules.scraper import TMDBScraper
    from app.repositories import download_requests
    from tests.test_logs_batch_correction import CANDIDATE, _OfflineScraper, _entries

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        rules = replace(RULES, clean_empty=False)
        stack.enter_context(patch.object(OrganizeRules, "from_config", return_value=rules))
        stack.enter_context(patch.object(OrganizeRules, "for_source", return_value=rules))
        cloud = _offline_drive(tmp_path)
        cloud.add_directory("stage", parent_id="source", name="MF-series")
        service = OrganizeCorrectionService(client=cast(GuangYaClient, cloud), scraper=cast(TMDBScraper, _OfflineScraper()))
        stack.enter_context(patch.object(logs_api, "OrganizeCorrectionService", return_value=service))
        manager = organize_tasks.OrganizeTaskManager()
        stack.enter_context(patch.object(logs_api, "get_organize_manager", return_value=manager))
        stack.enter_context(patch.object(organize_tasks, "get_organize_manager", return_value=manager))
        stack.enter_context(patch.object(manager, "_wake_download_tracker"))
        stack.callback(manager.shutdown, timeout=2)

        request_id, _ = download_requests.create_download_request("fixture-series-pack", "magnet")
        download_requests.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed", gy_isolated=1,
            gy_target_dir="stage", gy_staging_parent_dir="source", gy_staging_name="MF-series",
            gy_staging_cleanup_status="retained", organize_status="partial", organize_started=-1,
            organize_task_id="original-scan",
        )
        tokens = ["group-one", "group-two"]
        ids = []
        for episode, token in enumerate(tokens, 1):
            parent = f"release-{episode}"
            cloud.add_directory(parent, parent_id="stage")
            name = f"Fictional.Series.2024.S01E{episode:02d}.mkv"
            file_id = f"video-{episode}"
            cloud.add_file(file_id, name, parent_id=parent)
            etag = cloud.files[file_id]["etag"]
            directory = f"/MF-series/{parent}"
            log_id = db.add_organize_log(
                "guangya", directory, "", file_id, "manual", source_dir_id="stage", media_type="tv",
                original_parent_id=parent, original_name=name, current_parent_id=parent, current_name=name,
            )
            db.add_organize_log_items(log_id, [{
                "file_id": file_id, "role": "video", "status": "manual", "size": 4, "etag": etag,
                "original_parent_id": parent, "original_name": name, "current_parent_id": parent, "current_name": name,
            }])
            ids.append(log_id)
            repo.create_organize_confirmation(
                token=token, fingerprint=token, chat_id="offline", source_name="stage", directory_path=directory,
                organize_task_id="original-scan", expires_at="2099-01-01 00:00:00",
                review_requested=True, review_ready=True,
                payload={
                    "source_dir_id": "stage", "source_parent_id": parent, "organize_task_id": "original-scan",
                    "_confirmation_batch": "original-batch", "_notification_suppressed": True,
                    "download_request_ids": [request_id], "rules": {"clean_empty": False},
                    "files": [{"file_id": file_id, "parent_id": parent, "name": name, "size": 4, "etag": etag}],
                },
            )
        neighbor = card("other-video", "source", "source", "Other.Series.S01E01.mkv")
        before_neighbor = dict(assert_present(repo.get_organize_confirmation(neighbor)))
        failed_member = remaining == "failed-member"
        if remaining == "unlogged-residual":
            cloud.add_file("unlogged", "Untracked.mkv", parent_id="stage")
        elif failed_member:
            cloud.fail_rename_ids.add("video-2")

        entries = [{**entry, "confirmation_id": token} for entry, token in zip(_entries(ids), tokens, strict=True)]
        batch = {"action": "reorganize", "entries": entries, "candidate": CANDIDATE}
        preview = post(client, "/batch/preview", **batch)
        assert preview["can_execute"], preview
        assert cloud.write_calls == []
        accepted = post(client, "/batch", **batch, preview_digest=preview["preview_digest"])
        assert manager.shutdown(timeout=5)
        task = assert_present(manager.task_result(accepted["task_id"]))
        assert task["status"] == ("partial" if failed_member else "completed"), task
        assert [row["log_id"] for row in task["result"]["completed"]] == (ids[:1] if failed_member else ids)
        if failed_member:
            [failure] = task["result"]["failed"]
            assert failure["log_id"] == ids[1] and "test rename failure: video-2" in failure["error"]
            assert cloud.files["video-2"]["parent_id"] == "release-2"
            assert log_states(ids[:1]) == [("success", "success")]
        else:
            assert log_states(ids) == [("success", "success")] * 2
            assert sum(call[0] == "move" for call in cloud.write_calls) == 2
        assert dict(assert_present(repo.get_organize_confirmation(neighbor))) == before_neighbor

        request = assert_present(download_requests.get_download_request(request_id))
        frozen = post(client, "/confirmations/query", confirmation_ids=tokens, status="all")
        warnings = task["result"]["warnings"]
        assert len(warnings) == 1 and warnings[0].strip(), warnings
        if remaining != "empty":
            assert request["organize_status"] == "partial"
            assert frozen["counts"] == {"pending": 2}
            assert {row["review_status"] for row in frozen["items"]} == {"pending"}
            if remaining == "unlogged-residual":
                assert cloud.files["unlogged"]["parent_id"] == "stage"
                assert "仍有媒体、伴随或其他文件" in warnings[0]
            else:
                assert "未完成或缺少凭据的媒体组" in warnings[0]
        else:
            assert request["organize_status"] == "completed"
            assert request["gy_staging_cleanup_status"] == "skipped"
            assert "按策略保留" in warnings[0]
            assert frozen["counts"] == {"completed": 2}
            assert {row["review_status"] for row in frozen["items"]} == {"cancelled"}
            assert {row["confirmation_id"]: row["log_ids"] for row in frozen["items"]} == dict(
                zip(tokens, ([log_id] for log_id in ids), strict=True),
            )


def test_low_confidence_same_season_remakes_archive_separately(tmp_path):
    from app.modules.organize import Organizer, OrganizePlan
    from app.modules.scraper import RecognitionResult, TMDBScraper, extract_recognition_context

    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        cloud = _offline_drive(tmp_path)
        _bind_provider(stack, cloud)
        organizer = Organizer(client=cast(GuangYaClient, cloud), scraper=TMDBScraper())
        stack.callback(organizer.close)

        def plans_for(suffix):
            result = []
            for index, (year, season, episode, tmdb_id) in enumerate(suffix):
                name = f"Fictional.Series.{year}.S{season:02}E{episode:02}.mkv"
                ident = f"clip-{index}"
                context = extract_recognition_context(name, "/incoming/Same-Name")
                item = RecognitionResult(
                    tmdb_id=tmdb_id, title="Fictional Series", year=year, media_type="tv",
                    provider="tmdb", external_id=tmdb_id, context=context, confidence=0.6,
                    need_confirm=True, status="low_confidence", error="低置信度需人工确认",
                )
                result.append(OrganizePlan(
                    ident, name, "/incoming/Same-Name", "source", 800_000_000,
                    f"etag-{ident}", action="skip", match=item,
                    recognition_parent_path=context.parent_path,
                ))
            return result

        good = organizer._build_confirmation_groups(
            plans_for([("2001", 1, 1, "11"), ("2002", 2, 1, "11")]), {},
            source_dir_id="source", source_name="incoming", rules=RULES,
        )
        assert len(good) == 1
        assert [(i["season"], i["episode"]) for i in good[0]["files"]] == [(1, 1), (2, 1)]
        assert good[0]["candidates"][0]["support"] == 2
        mixed_plans = plans_for([("2001", 1, 1, "11"), ("2020", 1, 2, "22")])
        mixed = organizer._build_confirmation_groups(
            mixed_plans, {}, source_dir_id="source", source_name="incoming", rules=RULES,
        )
        assert len(mixed) == 2
        for plan in mixed_plans:
            cloud.add_file(plan.file_id, plan.original_name)
            cloud.files[plan.file_id]["size"] = plan.size
            log(plan.file_id, "source", "source", plan.original_name)
        entries = []
        for group in mixed:
            actions = confirmations.create_confirmation_actions(
                group, RULES, chat_id="offline", notification_suppressed=True,
            )
            entries.append({"confirmation_id": actions[0].callback_data.split(":")[1], "candidate_index": 0})
        preview = post(client, "/confirmations/preview", entries=entries)
        assert [item["candidate"]["tmdb_id"] for item in preview["items"]] == ["11", "22"]
        accepted = post(client, "/confirmations/submit", entries=entries, digest=preview["digest"])
        assert accepted["accepted"] == 2
        for entry in entries:
            assert _execute(entry["confirmation_id"], index=0)["stats"]["moved"] == 1
        assert "2001" in cloud.files[mixed_plans[0].file_id]["name"]
        assert "2020" in cloud.files[mixed_plans[1].file_id]["name"]
        rows = recognition.list_tmdb_locks()
        assert len(rows) == 2
        assert {(row["parent_path"], row["media_type"], row["season"], row["lock_source"]) for row in rows} == {
            ("incoming/Same-Name", "tv", 1, "manual"),
        }
        locks = {row["raw_name"]: row["tmdb_id"] for row in rows}
        assert locks == {mixed_plans[0].original_name: "11", mixed_plans[1].original_name: "22"}

        # 按升级前的混组形状持久化，验证旧 Web 卡和已排队旧票都无法写入。
        previous_writes = list(cloud.write_calls)
        old_group = {**mixed[0], "files": [*mixed[0]["files"], *mixed[1]["files"]]}
        actions = confirmations.create_confirmation_actions(
            old_group, RULES, chat_id="offline", notification_suppressed=True,
        )
        old_token = actions[0].callback_data.split(":")[1]
        entries = [{"confirmation_id": old_token, "candidate_index": 0}]
        preview = client.post(PREFIX + "/confirmations/preview", json={"entries": entries})
        assert preview.status_code == 400
        assert "作品标记冲突" in preview.text
        repo.claim_organize_confirmation(old_token, chat_id="offline", selected_index=0)
        with pytest.raises(ValueError, match="原始季号、年份或作品标记冲突"):
            _execute(old_token, index=0)
        assert cloud.write_calls == previous_writes
        assert {row["raw_name"]: row["tmdb_id"] for row in recognition.list_tmdb_locks()} == locks
        assert recognition.list_tmdb_locks() == rows


def test_changed_candidate_skip_settles_both_scans_immediately():
    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        name = "Fictional.Series.S01E01.mkv"
        first = log("video", "source", "source", name)
        old = card("video", "source", "source", name, candidate="11")
        second = log("video", "source", "source", name)
        new = card("video", "source", "source", name, candidate="22")
        first_skip = post(client, "/confirmations/skip", confirmation_ids=[new])
        second_skip = post(client, "/confirmations/skip", confirmation_ids=[old])
        assert (first_skip["skipped"], second_skip["failed"]) == (1, 1)
        assert log_states([first, second]) == [("skipped", "skipped")] * 2
        db.init_db()
        assert log_states([first, second]) == [("skipped", "skipped")] * 2


def test_batch_preview_and_queue_reject_overlapping_members():
    with isolated_test_database(), case() as client, ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        first = card("shared", "source-a", "parent", "Series.S01E01.mkv")
        second = card("shared", "source-b", "parent", "Series.S01E01.mkv", candidate="22")
        entries = [{"confirmation_id": token, "candidate_index": 0} for token in (first, second)]
        preview = client.post(PREFIX + "/confirmations/preview", json={"entries": entries})
        assert preview.status_code == 400 and "相同文件" in preview.text
        for item, accepted in zip(entries, (1, 0), strict=True):
            result = post(client, "/confirmations/preview", entries=[item])
            actual = post(client, "/confirmations/submit", entries=[item], digest=result["digest"])
            assert actual["accepted"] == accepted
        assert assert_present(repo.get_organize_confirmation(second))["status"] == "pending"


@pytest.mark.parametrize("already_claimed", [False, True])
def test_rescan_fences_queued_or_preparing_old_worker(tmp_path, already_claimed):
    with isolated_test_database(), ExitStack() as stack:
        for context in options():
            stack.enter_context(context)
        cloud = _offline_drive(tmp_path)
        name = "Series.S01E01.mkv"
        cloud.add_file("video", name)
        cloud.files["video"]["size"] = 800_000_000
        _bind_provider(stack, cloud)
        first = log("video", "source", "source", name)
        old = card("video", "source", "source", name)
        confirmations.start_confirmation(old, 0, chat_id="offline", dispatch=False)

        def rescan():
            second = log("video", "source", "source", name)
            return second, card("video", "source", "source", name, candidate="22")

        if already_claimed:
            from app.modules.organize import Organizer

            seen = []
            build_plans = Organizer._build_plans

            def rescan_after_planning(organizer, scan, context, *args, **kwargs):
                planned = build_plans(organizer, scan, context, *args, **kwargs)
                if not context.dry_run:
                    seen.append(rescan())
                return planned

            with patch.object(Organizer, "_build_plans", rescan_after_planning):
                with pytest.raises(ValueError, match="新的候选卡已替代"):
                    _execute(old, index=0)
            [(second, new)] = seen
        else:
            second, new = rescan()
            assert repo.claim_queued_organize_confirmation(old) is None
        assert cloud.write_calls == []
        assert log_states([first, second]) == [("manual", "manual")] * 2
        assert assert_present(repo.get_organize_confirmation(new))["status"] == "pending"
