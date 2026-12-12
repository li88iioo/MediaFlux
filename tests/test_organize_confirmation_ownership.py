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


def card(ident, source, parent, name, *, candidate="11"):
    group = {
        "identity": "Fictional Series", "source_dir_id": source, "source_parent_id": parent,
        "directory": f"/{source}/{parent}", "reason": "低置信度",
        "files": [{"file_id": ident, "name": name, "parent_id": parent,
                   "size": 800_000_000, "season": 1, "episode": 1}],
        "candidates": [{"tmdb_id": candidate, "title": "Fictional Series", "year": "2021",
                        "provider": "tmdb", "media_type": "tv", "score": 0.7}],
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
                                   parent_id=self.directory_parents[file_id] or "0")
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
        locks = {row["raw_name"]: row["tmdb_id"] for row in recognition.list_tmdb_locks()}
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
