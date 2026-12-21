"""真实批量纠偏服务/API 回归测试；云端与 SQLite 均隔离在临时资源中。"""
from __future__ import annotations

from tests.support import PagedDirectoryTestMixin, assert_present

from collections.abc import Iterator

from app.modules.process_lock import CrossProcessLock

from typing import cast
from app.clients.guangya import GuangYaClient
from app.modules.scraper import TMDBScraper

import copy
import json
import re
import shutil
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app import database as db
from app.clients.guangya import GuangYaFile
from app.modules import telegram_confirmation_batch as batch
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
from app.modules.organize import OrganizeRules
from app.modules.organize_correction import OrganizeCorrectionService
from app.modules.scraper import MatchResult
from app.repositories import organize_confirmations as confirmation_repo
from tests.support import authenticated_session, isolated_test_database, media_refresh_providers, release_parse_result


CANDIDATE = {
    "tmdb_id": "4242",
    "media_type": "tv",
    "title": "Selected Series",
    "year": "2024",
}
CHAPTER_CANDIDATE = {**CANDIDATE, "title": "桃源暗鬼"}
CHAPTER_DIRECTORY = "桃源暗鬼：日光·華嚴瀑布篇"


def _chapter_name(episode: int, title: str = CHAPTER_DIRECTORY) -> str:
    return f"[ANi] {title} - {episode:02d} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"


class _OfflineScraper:
    """只替代候选确认与解析，不替代纠偏服务的预览或写入链路。"""

    def __init__(self) -> None:
        self.closed = False
        self.confirmed: list[tuple[str, str]] = []

    def match_from_tmdb(self, tmdb_id: str, media_type: str) -> MatchResult:
        return MatchResult(
            tmdb_id=tmdb_id,
            title="Selected Series",
            year="2024",
            media_type=media_type,
            confidence=1.0,
            locked=True,
            provider="tmdb",
            external_id=tmdb_id,
        )

    def confirm(
        self,
        raw_name: str,
        tmdb_id: str,
        title: str,
        year: str,
        media_type: str,
        **kwargs: Any,
    ) -> MatchResult:
        del raw_name, kwargs
        self.confirmed.append((tmdb_id, media_type))
        return MatchResult(
            tmdb_id=tmdb_id,
            title=title,
            year=year,
            media_type=media_type,
            confidence=1.0,
            locked=True,
            status="confirmed",
            provider="tmdb",
            external_id=tmdb_id,
        )

    def get_detail(
        self, tmdb_id: str, media_type: str, force_refresh: bool = False,
    ) -> dict[str, Any]:
        del force_refresh
        title, year = "Selected Series", "2024"
        return {
            "id": tmdb_id,
            "name": title,
            "title": title,
            "original_name": title,
            "original_title": title,
            "first_air_date": f"{year}-01-01" if media_type == "tv" else "",
            "release_date": f"{year}-01-01" if media_type == "movie" else "",
            "genres": [],
            "origin_country": ["US"],
            "original_language": "en",
        }

    def parse_media(self, filename: str, parent_path: str = "", match: Any = None):
        found = re.search(r"[sS](\d{1,3})[eE](\d{1,3})", filename)
        fields: dict[str, Any] = {
            "type": getattr(match, "media_type", "tv"),
            "title": getattr(match, "title", ""),
        }
        if found:
            fields.update(season=int(found.group(1)), episode=int(found.group(2)))
        return release_parse_result(fields, filename=filename, parent_path=parent_path)

    def close(self) -> None:
        self.closed = True


class _MemoryCloud(PagedDirectoryTestMixin):
    """临时目录 backing 的光鸭协议替身，保留真实读校验和 move/rename 行为。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.logged_in = True
        self.directories: dict[str, Path] = {}
        self.directory_parents: dict[str, str] = {}
        self.directory_names: dict[str, str] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.write_calls: list[tuple[Any, ...]] = []
        self.list_calls: list[str] = []
        self.fail_rename_ids: set[str] = set()
        self.closed = False

    def add_directory(self, directory_id: str, *, parent_id: str = "", name: str | None = None) -> None:
        if directory_id in self.directories:
            return
        path = self.root / directory_id
        path.mkdir(parents=True, exist_ok=True)
        self.directories[directory_id] = path
        self.directory_parents[directory_id] = parent_id
        self.directory_names[directory_id] = name or directory_id

    def add_file(
        self,
        file_id: str,
        name: str,
        *,
        parent_id: str = "source",
        size: int = 4,
        etag: str | None = None,
    ) -> Path:
        self.add_directory(parent_id)
        path = self.directories[parent_id] / name
        path.write_bytes((file_id.encode("utf-8") or b"file")[:1] * size)
        self.files[file_id] = {
            "name": name,
            "parent_id": parent_id,
            "size": size,
            "etag": etag or f"etag-{file_id}",
            "path": path,
        }
        return path

    def _as_file(self, file_id: str, record: dict[str, Any] | None = None) -> GuangYaFile:
        item = record or self.files[file_id]
        return GuangYaFile(
            file_id,
            item["name"],
            False,
            item["size"],
            item["etag"],
            item["parent_id"],
        )

    def file_info(self, file_id: str) -> GuangYaFile | None:
        record = self.files.get(file_id)
        return self._as_file(file_id, record) if record else None

    def list_dir(self, directory_id: str) -> list[GuangYaFile]:
        self.list_calls.append(directory_id)
        directories = [
            GuangYaFile(
                child_id,
                self.directory_names[child_id],
                True,
                0,
                "",
                directory_id,
            )
            for child_id, parent_id in self.directory_parents.items()
            if parent_id == directory_id
        ]
        files = [
            self._as_file(file_id, record)
            for file_id, record in self.files.items()
            if record["parent_id"] == directory_id
        ]
        return [*directories, *files]

    def create_dir(self, name: str, parent_id: str) -> str:
        directory_id = f"dir-{len(self.directories) + 1}"
        parent = self.directories[parent_id]
        path = parent / name
        path.mkdir(parents=False, exist_ok=False)
        self.directories[directory_id] = path
        self.directory_parents[directory_id] = parent_id
        self.directory_names[directory_id] = name
        self.write_calls.append(("mkdir", directory_id, parent_id, name))
        return directory_id

    def move(self, file_ids: list[str], target_parent_id: str) -> None:
        target_dir = self.directories[target_parent_id]
        for file_id in file_ids:
            record = self.files[file_id]
            old_path = Path(record["path"])
            new_path = target_dir / old_path.name
            shutil.move(str(old_path), new_path)
            record["path"] = new_path
            record["parent_id"] = target_parent_id
            self.write_calls.append(("move", file_id, target_parent_id))

    def rename(self, file_id: str, name: str) -> None:
        if file_id in self.fail_rename_ids:
            raise OSError(f"test rename failure: {file_id}")
        record = self.files[file_id]
        old_path = Path(record["path"])
        new_path = old_path.with_name(name)
        old_path.rename(new_path)
        record["path"] = new_path
        record["name"] = name
        self.write_calls.append(("rename", file_id, name))

    def external_rename(self, file_id: str, name: str) -> None:
        record = self.files[file_id]
        old_path = Path(record["path"])
        new_path = old_path.with_name(name)
        old_path.rename(new_path)
        record["path"] = new_path
        record["name"] = name

    def close(self) -> None:
        self.closed = True


class _Harness:
    def __init__(self, root: Path) -> None:
        self.cloud = _MemoryCloud(root / "cloud")
        self.cloud.add_directory("archive")
        self.scraper = _OfflineScraper()
        self.services: list[OrganizeCorrectionService] = []

    def service(self) -> OrganizeCorrectionService:
        service = OrganizeCorrectionService(client=cast(GuangYaClient, self.cloud), scraper=cast(TMDBScraper, self.scraper))
        self.services.append(service)
        return service

    def close(self) -> None:
        for service in self.services:
            service.close()
        self.scraper.close()
        self.cloud.close()


@pytest.fixture

def isolated_db():
    with isolated_test_database("batch-correction.db"):
        yield


@pytest.fixture

def archive_rules(monkeypatch: pytest.MonkeyPatch):
    # 从真实规则对象派生，仅将隔离云盘根固定为 archive；不改进程/仓库配置。
    rules = copy.deepcopy(OrganizeRules.from_config())
    rules.target_dir_id = "archive"

    def isolated_rules(cls):
        del cls
        return copy.deepcopy(rules)

    monkeypatch.setattr(OrganizeRules, "from_config", classmethod(isolated_rules))
    return rules


@pytest.fixture

def harness(tmp_path: Path, archive_rules) -> Iterator[_Harness]:
    del archive_rules
    value = _Harness(tmp_path)
    try:
        yield value
    finally:
        value.close()


def _add_log(
    cloud: _MemoryCloud,
    filename: str,
    *,
    old_tmdb_id: str = "",
    old_media_type: str = "tv",
    old_title: str = "Misidentified title",
    parent_id: str = "source",
    original_path: str = "/incoming/Series",
    release_parse: dict[str, Any] | None = None,
    log_file_id: str | None = None,
    status: str = "success",
) -> int:
    file_id = log_file_id or f"file-{len(cloud.files) + 1}"
    cloud.add_file(file_id, filename, parent_id=parent_id)
    log_id = db.add_organize_log(
        source="guangya",
        original_path=original_path,
        new_path="",
        file_id=file_id,
        status=status,
        tmdb_id=old_tmdb_id,
        operation_type="organize",
        source_dir_id="source-config",
        original_parent_id=parent_id,
        original_name=filename,
        current_parent_id=parent_id,
        current_name=filename,
        media_type=old_media_type,
        title=old_title,
        year="1900" if old_tmdb_id else "",
        season=None,
        episode=None,
        release_parse=release_parse,
    )
    record = cloud.files[file_id]
    db.add_organize_log_items(log_id, [{
        "file_id": file_id,
        "role": "video",
        "original_parent_id": parent_id,
        "original_name": filename,
        "current_parent_id": parent_id,
        "current_name": filename,
        "size": record["size"],
        "etag": record["etag"],
        "status": status,
    }])
    return log_id


def _pending_group(harness: _Harness, episodes: int, *, batch: str = "", chat: str = "",
                   filenames: tuple[str, ...] = ()) -> tuple[list[int], dict]:
    names = filenames or tuple(f"Series.S01E{episode:02}.mkv" for episode in range(1, episodes + 1))
    ids = [_add_log(harness.cloud, name, status="manual") for name in names]
    subtitle_id = "subtitle-1"
    harness.cloud.add_file(subtitle_id, f"{Path(names[0]).stem}.zh.srt")
    subtitle = harness.cloud.files[subtitle_id]
    db.add_organize_log_items(ids[0], [{
        "file_id": subtitle_id, "role": "subtitle", "status": "manual",
        "original_parent_id": subtitle["parent_id"], "current_parent_id": subtitle["parent_id"],
        "original_name": subtitle["name"], "current_name": subtitle["name"],
        "size": subtitle["size"], "etag": subtitle["etag"],
    }])

    def snapshot(file_id: str) -> dict:
        item = harness.cloud.files[file_id]
        return {"file_id": file_id, **{key: item[key] for key in ("name", "parent_id", "size", "etag")}}

    payload = {
        "source_dir_id": "source-config", "source_parent_id": "source",
        "files": [snapshot(assert_present(db.get_organize_log(log_id))["file_id"]) for log_id in ids],
        "companions": [snapshot(subtitle_id)], "_notification_suppressed": True,
    }
    if batch:
        payload["_confirmation_batch"] = batch
        payload["_notification_suppressed"] = False
    confirmation_repo.create_organize_confirmation(
        token="pending-group", fingerprint="pending-group", chat_id=chat, source_name="incoming",
        directory_path="/incoming/Series", payload=payload, expires_at="2099-01-01 00:00:00",
    )
    return ids, payload


def _entries(log_ids: list[int]) -> list[dict[str, Any]]:
    return [
        {
            "log_id": log_id,
            "expected_version": int(assert_present(db.get_organize_log(log_id))["version"]),
            "operation_token": f"batch-token-{log_id}",
        }
        for log_id in log_ids
    ]


def _preview(service: OrganizeCorrectionService, entries: list[dict[str, Any]], candidate=None):
    return service.preview_batch(entries, CANDIDATE if candidate is None else candidate)


@pytest.mark.parametrize("stale", [False, True, "file_changed"])
def test_agent_reorganize_frozen_log_position_without_prerename(
    isolated_db, harness: _Harness, archive_rules, monkeypatch, stale,
):
    """真实纠偏预览/文件执行：旧发布集号直接纠正；确认后改动不能被覆盖。"""
    import asyncio
    from types import SimpleNamespace
    from app import sdk
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.agent.errors import ToolPipelineError
    from app.modules import organize_correction, organize_tasks
    from tests.test_agent_sdk_effects import context_for, executor

    log_id = _add_log(harness.cloud, "Series - 19.mkv", old_tmdb_id="4242",
                      original_path="/动漫/MF-557-Series - 19")
    db.update_organize_log(log_id, status="failed", error="文件集号超出范围")
    callbacks = []
    def start(operation, reference, callback, **kwargs):
        callbacks.append(callback)
        return {"ok": True, "task_id": "log-correction-task"}

    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: SimpleNamespace(start_operation=start))
    archive_rules.link_strm = False
    monkeypatch.setattr(OrganizeCorrectionService, "_notify_reorganize_result", lambda *a, **kw: [])
    monkeypatch.setattr(OrganizeCorrectionService, "_finalize_reorganized_source", lambda *a, **kw: [])

    async def run():
        store = SQLiteKernelStore()
        context = await context_for(store)
        effects = executor(store)
        with sdk.call_owner(context.owner):
            detail = sdk.activity.organize_detail(log_id)
        assert detail["allowed_actions"]["reorganize"]
        arguments = {
            "log_id": log_id, "tmdb_id": "4242", "media_type": "tv", "season": 2, "episode": 6,
        }
        if stale == "file_changed":
            harness.cloud.rename("file-1", "changed.mkv")
            writes = list(harness.cloud.write_calls)
            with pytest.raises(ToolPipelineError, match="文件名已变化") as error:
                await effects.prepare("activity.reorganize", arguments, context=context)
            assert error.value.code == "precondition_failed"
            assert not callbacks and harness.cloud.write_calls == writes
            return
        proposal = await effects.prepare("activity.reorganize", arguments, context=context)
        plan = proposal.effect_plan
        assert plan is not None
        assert plan.preview["data"]["season"] == 2
        assert plan.preview["data"]["episode"] == 6
        assert "S02E06" in plan.preview["data"]["file_name"]
        assert not harness.cloud.write_calls and not callbacks
        if stale:
            db.update_organize_log(log_id, status="skipped")
            with pytest.raises(ToolPipelineError, match="版本已变化"):
                await effects.execute_confirmed(plan.plan_id, context=context)
            assert not callbacks and not harness.cloud.write_calls
            return
        completed = await effects.execute_confirmed(plan.plan_id, context=context)
        result = completed.outcome.public_content
        assert result["status"] == "accepted"
        assert result["data"]["log_id"] == log_id and len(callbacks) == 1
        assert not harness.cloud.write_calls
        assert callbacks[0]()["success"]
        row = db.get_organize_log(log_id)
        assert row is not None
        assert row["status"] == "success" and (row["season"], row["episode"]) == (2, 6)
        assert row["confirmation_actor"] == "agent"
        assert harness.scraper.confirmed == []
        with db.get_conn() as conn:
            assert conn.execute("SELECT count(*) FROM manual_episode_confirmations WHERE log_id=?", (log_id,)).fetchone()[0] == 0
        assert "S02E06" in row["current_name"]
        assert row["original_name"] == "Series - 19.mkv"
        with pytest.raises(ToolPipelineError):
            await effects.execute_confirmed(plan.plan_id, context=context)
        assert len(callbacks) == 1
    asyncio.run(run())


def test_preview_uses_explicit_candidate_keeps_episode_positions_and_does_not_write(
    isolated_db, harness: _Harness,
):
    del isolated_db
    cloud = harness.cloud
    ids = [
        _add_log(cloud, "Series.S01E01.mkv", old_tmdb_id="9999"),
        _add_log(cloud, "Series.S01E02.mkv", old_tmdb_id="" , old_media_type=""),
        _add_log(
            cloud,
            "Series.S04E99.mkv",
            old_tmdb_id="1111",
            release_parse={"manual_position": {
                "version": 1,
                "source": "manual_correction",
                "season": 2,
                "episode": 7,
            }},
        ),
    ]
    service = harness.service()
    entries = _entries(ids)

    preview = _preview(service, entries)

    assert preview["can_execute"] is True
    assert preview["errors"] == []
    assert [item["match"]["tmdb_id"] for item in preview["items"]] == ["4242"] * 3
    assert [(item["season"], item["episode"]) for item in preview["items"]] == [
        (1, 1), (1, 2), (2, 7),
    ]
    assert [item["manual_position"] for item in preview["items"]][-1] == {
        "version": 1,
        "source": "manual_correction",
        "season": 2,
        "episode": 7,
    }
    assert preview["preview_digest"]
    assert cloud.list_calls  # 预览通过真实 list_dir 检查源文件与云端目标。
    assert cloud.write_calls == []
    assert all(Path(cloud.files[f"file-{index}"]["path"]).exists() for index in range(1, 4))


def test_preview_rejects_unified_episode_and_legacy_implicit_batch(isolated_db, harness: _Harness):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Series.S01E01.mkv"),
        _add_log(harness.cloud, "Series.S01E02.mkv"),
    ]
    service = harness.service()
    entries = _entries(ids)

    with pytest.raises(ValueError, match="不能统一覆盖集号|保留每条记录的集号"):
        service.preview_batch(entries, {**CANDIDATE, "episode": 8})
    with pytest.raises(ValueError, match="选择正确作品并预览"):
        service.run_batch("reorganize", entries)
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest="")


def test_preview_rejects_different_original_titles_even_when_old_id_matches(
    isolated_db, harness: _Harness,
):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Alpha.S01E01.mkv", old_tmdb_id="7777"),
        _add_log(harness.cloud, "Beta.S01E02.mkv", old_tmdb_id="7777"),
    ]

    preview = _preview(harness.service(), _entries(ids))

    assert preview["can_execute"] is False
    assert {error["log_id"] for error in preview["errors"]} == set(ids)
    assert all("不同作品" in error["error"] for error in preview["errors"])


def test_preview_rejects_source_year_mismatch_for_same_title(isolated_db, harness: _Harness):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Reboot.2001.S01E01.mkv", old_tmdb_id="7777"),
        _add_log(harness.cloud, "Reboot.2020.S01E02.mkv", old_tmdb_id="7777"),
    ]

    preview = _preview(harness.service(), _entries(ids))

    assert preview["can_execute"] is False
    assert {error["log_id"] for error in preview["errors"]} == set(ids)
    assert all("不同作品" in error["error"] for error in preview["errors"])


@pytest.mark.parametrize("collision", ["same_file", "same_destination"])
def test_preview_rejects_same_physical_file_or_duplicate_destination(
    collision: str, isolated_db, harness: _Harness,
):
    del isolated_db
    if collision == "same_file":
        shared_id = "shared-physical-file"
        first = _add_log(harness.cloud, "Series.S01E01.mkv", log_file_id=shared_id)
        second = _add_log(harness.cloud, "Series.S01E01.mkv", log_file_id=shared_id)
    else:
        first = _add_log(
            harness.cloud, "Series.S01E01.mkv", parent_id="source-a",
        )
        second = _add_log(
            harness.cloud, "Series.S01E01.mkv", parent_id="source-b",
        )
    preview = _preview(harness.service(), _entries([first, second]))

    assert preview["can_execute"] is False
    assert {error["log_id"] for error in preview["errors"]} == {first, second}
    assert all("同一文件或同一目标" in error["error"] for error in preview["errors"])


def test_preview_blocks_tv_without_episode_number(isolated_db, harness: _Harness):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Series.S01.mkv"),
        _add_log(harness.cloud, "Series.S01E02.mkv"),
    ]

    preview = _preview(harness.service(), _entries(ids))

    assert preview["can_execute"] is False
    missing = next(item for item in preview["items"] if item["log_id"] == ids[0])
    assert "集号" in missing["error"]


def test_preview_reads_existing_cloud_destination_and_detects_source_rename(
    isolated_db, harness: _Harness,
):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Series.S01E01.mkv"),
        _add_log(harness.cloud, "Series.S01E02.mkv"),
    ]
    service = harness.service()
    entries = _entries(ids)
    first_preview = _preview(service, entries)
    assert first_preview["can_execute"] is True

    # 先独立验证预览后云端源文件名变化使 digest 失效。
    clean_file_id = f"file-{len(harness.cloud.files) + 1}"
    clean_ids = [
        _add_log(harness.cloud, "Other.S01E01.mkv", parent_id="source-other"),
        _add_log(harness.cloud, "Other.S01E02.mkv", parent_id="source-other"),
    ]
    clean_entries = _entries(clean_ids)
    clean_preview = _preview(service, clean_entries)
    assert clean_preview["can_execute"] is True
    writes_before = list(harness.cloud.write_calls)
    harness.cloud.external_rename(clean_file_id, "Other.externally-renamed.mkv")
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch(
            "reorganize", clean_entries,
            candidate=CANDIDATE,
            preview_digest=clean_preview["preview_digest"],
        )
    assert harness.cloud.write_calls == writes_before

    # 已存在的同名云端目标也必须在预览阶段拦截。
    path_parts = [part for part in first_preview["items"][0]["target_path"].split("/") if part]
    parent_id = "archive"
    for part in path_parts:
        match = next((row for row in harness.cloud.list_dir(parent_id) if row.is_dir and row.name == part), None)
        if match is None:
            parent_id = harness.cloud.create_dir(part, parent_id)
        else:
            parent_id = match.file_id
    harness.cloud.add_file(
        "preexisting-target",
        first_preview["items"][0]["items"][0]["to_name"],
        parent_id=parent_id,
    )
    target_preview = _preview(service, entries)
    assert target_preview["can_execute"] is False
    assert any("目标" in error["error"] or "已存在" in error["error"] for error in target_preview["errors"])


def test_preview_digest_is_invalidated_by_version_or_rules_change(isolated_db, harness: _Harness, archive_rules):
    del isolated_db
    first = _add_log(harness.cloud, "Series.S01E01.mkv")
    second = _add_log(harness.cloud, "Series.S01E02.mkv")
    service = harness.service()
    entries = _entries([first, second])
    preview = _preview(service, entries)
    assert preview["can_execute"] is True

    with db.get_conn() as conn:
        conn.execute("UPDATE organize_log SET version=version+1 WHERE id=?", (first,))
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch(
            "reorganize", entries,
            candidate=CANDIDATE,
            preview_digest=preview["preview_digest"],
        )

    # 重新生成版本有效的预览，再只改变本地规则快照。
    refreshed_entries = _entries([first, second])
    refreshed = _preview(service, refreshed_entries)
    assert refreshed["can_execute"] is True
    writes_before = list(harness.cloud.write_calls)
    archive_rules.target_dir_id = "archive-v2"
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch(
            "reorganize", refreshed_entries,
            candidate=CANDIDATE,
            preview_digest=refreshed["preview_digest"],
        )
    assert harness.cloud.write_calls == writes_before


def test_batch_execute_corrects_identity_returns_receipt_and_replay_is_idempotently_blocked(
    isolated_db, harness: _Harness,
):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Series.S01E01.mkv", old_tmdb_id="9999"),
        _add_log(harness.cloud, "Series.S01E02.mkv", old_tmdb_id=""),
    ]
    service = harness.service()
    entries = _entries(ids)
    preview = _preview(service, entries)
    assert preview["can_execute"] is True

    receipt = service.run_batch(
        "reorganize", entries,
        candidate=CANDIDATE,
        preview_digest=preview["preview_digest"],
    )

    assert receipt["success"] is True
    assert receipt["requested"] == 2
    assert [item["log_id"] for item in receipt["completed"]] == ids
    assert receipt["failed"] == []
    for log_id in ids:
        row = db.get_organize_log(log_id)
        assert row is not None
        assert row["status"] == "success"
        assert row["tmdb_id"] == CANDIDATE["tmdb_id"]
        assert row["title"] == CANDIDATE["title"]
    writes_after_first_execution = list(harness.cloud.write_calls)
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch(
            "reorganize", entries,
            candidate=CANDIDATE,
            preview_digest=preview["preview_digest"],
        )
    assert harness.cloud.write_calls == writes_after_first_execution


def test_batch_receipt_reports_partial_failure_without_replaying_completed_item(
    isolated_db, harness: _Harness,
):
    del isolated_db
    ids = [
        _add_log(harness.cloud, "Series.S01E01.mkv"),
        _add_log(harness.cloud, "Series.S01E02.mkv"),
    ]
    service = harness.service()
    entries = _entries(ids)
    preview = _preview(service, entries)
    assert preview["can_execute"] is True
    harness.cloud.fail_rename_ids.add("file-2")

    from app.modules.organize_tasks import OrganizeTaskManager
    manager = OrganizeTaskManager()
    manager._lock = cast(CrossProcessLock, threading.Lock())
    manager._lock.acquire()
    manager._task = {"id": "batch-files", "operation": "批量纠正", "status": "running"}
    manager._run_operation("batch-files", "批量纠正", "2条日志", lambda: service.run_batch(
        "reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"],
    ))
    assert manager.task_status()["status"] == "partial"
    task_result_result = manager.task_result("batch-files")
    assert task_result_result is not None
    receipt = task_result_result["result"]
    # 新任务接管当前槽位后，原批次逐条回执仍可按 ID 取得。
    manager._task = {"id": "later-task", "status": "running"}
    task_result_result_2 = manager.task_result("batch-files")
    assert task_result_result_2 is not None
    assert task_result_result_2["result"] == receipt
    assert harness.cloud.files["file-1"]["path"].is_file()
    assert harness.cloud.files["file-2"]["parent_id"] == "source"
    assert harness.cloud.files["file-2"]["path"].is_file()

    assert receipt["success"] is False
    assert [item["log_id"] for item in receipt["completed"]] == [ids[0]]
    assert [item["log_id"] for item in receipt["failed"]] == [ids[1]]
    get_organize_log_result = db.get_organize_log(ids[0])
    assert get_organize_log_result is not None
    assert get_organize_log_result["tmdb_id"] == CANDIDATE["tmdb_id"]
    writes_after_partial = list(harness.cloud.write_calls)
    with pytest.raises(ValueError, match="预览已失效|重新预览并确认"):
        service.run_batch(
            "reorganize", entries,
            candidate=CANDIDATE,
            preview_digest=preview["preview_digest"],
        )
    assert harness.cloud.write_calls == writes_after_partial


@pytest.mark.parametrize("changed_member", ["subtitle-1", "file-1"])
def test_batch_correction_preserves_external_rename_during_media_group(
    isolated_db, harness: _Harness, monkeypatch: pytest.MonkeyPatch, changed_member: str,
):
    del isolated_db
    cloud = harness.cloud
    ids = [_add_log(cloud, f"Series.S01E{episode:02}.mkv") for episode in (1, 2)]
    cloud.add_file("subtitle-1", "Series.S01E01.zh.srt")
    subtitle = cloud.files["subtitle-1"]
    db.add_organize_log_items(ids[0], [{
        "file_id": "subtitle-1", "role": "subtitle", "status": "success",
        "original_parent_id": "source", "current_parent_id": "source",
        "original_name": subtitle["name"], "current_name": subtitle["name"],
        "size": subtitle["size"], "etag": subtitle["etag"],
    }])
    service = harness.service()
    entries = _entries(ids)
    preview = _preview(service, entries)
    assert preview["can_execute"] is True
    rename = cloud.rename
    external_name = "User renamed" + Path(cloud.files[changed_member]["name"]).suffix
    if changed_member == "file-1":
        cloud.fail_rename_ids.add("subtitle-1")

    def rename_during_execution(file_id: str, name: str) -> None:
        rename(file_id, name)
        if file_id == "file-1" and name == preview["items"][0]["file_name"]:
            cloud.external_rename(changed_member, external_name)

    monkeypatch.setattr(cloud, "rename", rename_during_execution)
    receipt = service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"])

    assert cloud.files[changed_member]["name"] == external_name
    assert cloud.files[changed_member]["path"].is_file()
    assert [item["log_id"] for item in receipt["completed"]] == [ids[1]]
    assert [item["log_id"] for item in receipt["failed"]] == [ids[0]]
    detail = service.detail(ids[0])
    video, companion = detail["items"]
    steps = {step["file_id"]: step["status"] for step in detail["operations"]}
    if changed_member == "subtitle-1":
        assert (detail["status"], steps) == ("failed", {"file-1": "rolled_back", "subtitle-1": "failed"})
        assert video["current_parent_id"] == cloud.files["file-1"]["parent_id"] == "source"
        assert not any(call[:2] == ("move", "subtitle-1") for call in cloud.write_calls)
    else:
        assert (detail["status"], steps) == ("partial_failed", {"file-1": "rollback_failed", "subtitle-1": "failed"})
        assert (video["status"], video["current_name"]) == ("rollback_failed", external_name)
        assert video["current_parent_id"] == cloud.files["file-1"]["parent_id"] != "source"
        assert companion["current_parent_id"] == cloud.files["subtitle-1"]["parent_id"] == "source"
    writes = list(cloud.write_calls)
    with pytest.raises(ValueError, match="预览已失效"):
        service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"])
    assert cloud.write_calls == writes


@pytest.mark.parametrize("action", ["reorganize", "revert"])
@pytest.mark.parametrize("external_change", [True, False], ids=["external-change", "stale-read"])
def test_batch_transition_checks_location_between_writes(
    isolated_db, harness: _Harness, monkeypatch: pytest.MonkeyPatch, action: str, external_change: bool,
):
    del isolated_db
    cloud = harness.cloud
    ids = [_add_log(cloud, f"Series.S01E{episode:02}.mkv") for episode in (1, 2)]
    service = harness.service()
    entries = _entries(ids)
    digest = str(_preview(service, entries)["preview_digest"])
    if action == "revert":
        assert service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest=digest)["success"]
        entries = [{**entry, "operation_token": f"undo-{entry['log_id']}"} for entry in _entries(ids)]

    before = assert_present(cloud.file_info("file-1"))
    info, move, rename = cloud.file_info, cloud.move, cloud.rename
    cloud.add_directory("external")
    lagging = observed_stale = False

    def read(file_id: str) -> GuangYaFile | None:
        nonlocal lagging, observed_stale
        if file_id == "file-1" and lagging:
            lagging = False
            observed_stale = True
            return before
        return info(file_id)

    def move_with_race(file_ids: list[str], parent_id: str) -> None:
        nonlocal lagging
        move(file_ids, parent_id)
        if action == "reorganize" and file_ids == ["file-1"] and parent_id != before.parent_id:
            if external_change:
                cloud.external_rename("file-1", "User renamed.mkv")
            else:
                lagging = True

    def rename_with_race(file_id: str, name: str) -> None:
        nonlocal lagging
        rename(file_id, name)
        if action == "revert" and file_id == "file-1" and name != before.name:
            if external_change:
                move([file_id], "external")
            else:
                lagging = True

    monkeypatch.setattr(cloud, "file_info", read)
    monkeypatch.setattr(cloud, "move", move_with_race)
    monkeypatch.setattr(cloud, "rename", rename_with_race)
    result = (
        service.run_batch(action, entries) if action == "revert"
        else service.run_batch(action, entries, candidate=CANDIDATE, preview_digest=digest)
    )
    remote = assert_present(info("file-1"))
    if external_change:
        if action == "reorganize":
            assert remote.name == "User renamed.mkv"
        else:
            assert remote.parent_id == "external"
        assert [row["log_id"] for row in result["completed"]] == [ids[1]]
        assert [row["log_id"] for row in result["failed"]] == [ids[0]]
        detail = service.detail(ids[0])
        item = detail["items"][0]
        assert (detail["status"], item["status"]) == ("partial_failed", "rollback_failed")
        assert (item["current_parent_id"], item["current_name"]) == (remote.parent_id, remote.name)
    else:
        assert observed_stale
        assert result["success"]
        assert [row["log_id"] for row in result["completed"]] == ids


@pytest.fixture
def logs_api_client(
    isolated_db, harness: _Harness, monkeypatch: pytest.MonkeyPatch,
):
    del isolated_db
    from app.routes import logs_api

    api = FastAPI()
    api.add_middleware(SessionMiddleware, secret_key="batch-correction-test-session")
    api.include_router(logs_api.router)

    @api.post("/__test/login")
    def _test_login(request: Request):
        request.session.update(authenticated_session())
        return {"ok": True}

    monkeypatch.setattr(logs_api, "OrganizeCorrectionService", harness.service)
    with TestClient(api) as client:
        yield client


@pytest.fixture
def chapter_tmdb(harness: _Harness, monkeypatch: pytest.MonkeyPatch):
    detail = {"id": 4242, "name": CHAPTER_CANDIDATE["title"], "first_air_date": "2024-01-01",
              "seasons": [{"season_number": n, "name": f"Season {n}", "episode_count": 16} for n in (1, 2)]}
    monkeypatch.setattr(TMDBScraper, "get_detail", lambda self, *_args, **_kwargs: detail)
    monkeypatch.setattr(TMDBScraper, "get_detail_with_credits", lambda self, *_args: detail)
    monkeypatch.setattr(harness, "scraper", TMDBScraper())
    return detail


def test_restored_recycle_requires_a_new_manual_preview_and_confirmation(
    logs_api_client, harness: _Harness, archive_rules, monkeypatch: pytest.MonkeyPatch, request,
):
    from time import monotonic, sleep

    from app.modules import organize_correction, organize_tasks
    from app.repositories import organize_history
    from app.routes import logs_api

    class Interrupted(BaseException):
        pass

    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    manager = organize_tasks.OrganizeTaskManager()
    request.addfinalizer(lambda: manager.shutdown(timeout=2))
    monkeypatch.setattr(manager, "_wake_download_tracker", lambda: None)
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(logs_api, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    cloud = harness.cloud
    log_id = _add_log(cloud, "Series.S01E01.mkv", log_file_id="video")
    subtitle_path = cloud.add_file("subtitle", "Series.S01E01.zh.srt")
    subtitle = cloud.files["subtitle"]
    db.add_organize_log_items(log_id, [{
        "file_id": "subtitle", "role": "subtitle",
        "original_parent_id": "source", "current_parent_id": "source",
        "original_name": subtitle["name"], "current_name": subtitle["name"],
        "size": subtitle["size"], "etag": subtitle["etag"],
    }])
    recycle_bin = cloud.root / "recycled-subtitle"

    def recycle(ids):
        assert ids == ["subtitle"]
        cloud.files.pop("subtitle")
        subtitle_path.rename(recycle_bin)
        cloud.write_calls.append(("recycle", "subtitle"))
        return True

    monkeypatch.setattr(cloud, "delete", recycle, raising=False)
    monkeypatch.setattr(cloud, "list_recycle", lambda: [], raising=False)
    monkeypatch.setattr(cloud, "credential_generation", 17, raising=False)

    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    endpoint = f"/api/logs/organize/{log_id}"
    candidate = {**CANDIDATE, "season": 1, "episode": 1}
    preview_before = client.post(f"{endpoint}/reorganize/preview", json=candidate)
    assert preview_before.status_code == 200, preview_before.text
    old = preview_before.json()
    original_token = "original-subtitle-recycle"
    finish_step = organize_history.finish_organize_operation_step

    def interrupt(step_id, status, error=""):
        assert finish_step(step_id, status, error)
        raise Interrupted()

    with monkeypatch.context() as fault:
        fault.setattr(organize_history, "finish_organize_operation_step", interrupt)
        with pytest.raises(Interrupted):
            harness.service().run_batch("delete", [{
                "log_id": log_id, "operation_token": original_token, "expected_version": old["version"],
            }], "DELETE")
    recycle_bin.rename(subtitle_path)
    cloud.files["subtitle"] = subtitle
    db.init_db()

    def receipt(response):
        assert response.status_code == 200, response.text
        task_id = response.json()["task_id"]
        deadline = monotonic() + 3
        while monotonic() < deadline:
            status = manager.task_status()
            if status.get("id") == task_id and status["status"] not in {"running", "stopping"}:
                return status
            sleep(0.01)
        pytest.fail("后台操作没有结算")

    current = client.get(endpoint).json()
    assert current["delete_verification_pending"]
    verification = receipt(client.request("DELETE", endpoint, json={
        "confirm": "DELETE", "operation_token": "verify-restoration", "expected_version": current["version"],
    }))
    assert (verification["result"]["restored"], verification["result"]["deleted"]) == (1, 0)
    assert subtitle_path.is_file()
    assert cloud.write_calls == [("recycle", "subtitle")]

    new = client.post(f"{endpoint}/reorganize/preview", json=candidate)
    assert new.status_code == 200, new.text
    fresh = new.json()
    assert fresh["version"] > current["version"] and fresh["items"] == old["items"]

    def confirm(preview, token):
        return client.post(f"{endpoint}/reorganize", json={
            **candidate, "operation_token": token, "expected_version": preview["version"],
            "preview_digest": preview["preview_digest"],
        })

    assert confirm(old, "stale-preview-token").status_code == 409
    assert confirm(fresh, original_token).status_code == 409
    assert cloud.write_calls == [("recycle", "subtitle")]
    task = receipt(confirm(fresh, "fresh-manual-preview"))
    assert task["status"] == "completed", task
    assert [files for action, files, *_ in cloud.write_calls if action == "move"] == ["video", "subtitle"]
    assert cloud.files["video"]["parent_id"] == cloud.files["subtitle"]["parent_id"] != "source"


def test_selected_confirmation_poll_skips_pending_log_resolution(
    logs_api_client, harness: _Harness, monkeypatch: pytest.MonkeyPatch,
):
    _pending_group(harness, 1)
    confirmation_repo.create_organize_confirmation(
        token="executed-group", fingerprint="executed-group", chat_id="", source_name="incoming",
        directory_path="/incoming/Done", payload={"files": [{"file_id": "done", "name": "Done.mkv"}]},
        expires_at="2099-01-01 00:00:00",
    )
    confirmation_repo.update_organize_confirmation("executed-group", status="completed")
    executed_log = db.add_organize_log(
        "guangya", "/incoming/Done", "/archive/Done", "done", "success",
        operation_token="recognition-confirm:executed-group",
    )

    def unexpected_resolution(*_args):
        pytest.fail("普通确认状态回读触发了待确认日志归属查询")

    monkeypatch.setattr(confirmation_repo, "_pending_reorganize_log_ids", unexpected_resolution)
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    url = "/api/logs/organize/confirmations"
    tokens = ["pending-group", "executed-group"]
    selected = {"confirmation_ids": tokens, "status": "all", "page": 1, "page_size": 20}
    for response in (
        client.post(f"{url}/query", json=selected),
        client.post(f"{url}/query", json={**selected, "include_correction_logs": False}),
        client.get(url, params={"confirmation_ids": ",".join(tokens), "status": "all"}),
    ):
        assert response.status_code == 200, response.text
        assert {item["confirmation_id"]: item["log_ids"] for item in response.json()["items"]} == {
            "pending-group": [], "executed-group": [executed_log],
        }
    assert client.post(f"{url}/query", json={**selected, "include_correction_logs": "false"}).status_code == 400


def test_pending_group_handoff_and_retry_settle_all_eight_logs(
    logs_api_client, harness: _Harness, archive_rules, monkeypatch: pytest.MonkeyPatch,
):
    with monkeypatch.context() as clock:
        clock.setattr(db, "now", lambda: "2026-01-01 00:00:00")
        log_ids, _ = _pending_group(harness, 8)
    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    query = "/api/logs/organize/confirmations/query"
    selection = {"confirmation_ids": ["pending-group"], "status": "all", "include_correction_logs": True}
    listed, = client.get(query.removesuffix("/query")).json()["items"]
    assert listed["status"] == "pending" and listed["log_ids"] == []
    response = client.post(query, json=selection)
    assert response.status_code == 200, response.text
    item, = response.json()["items"]
    assert item["status"] == "pending"
    assert item["log_ids"] == log_ids
    assert len(item["files"]) == 8
    assert harness.cloud.write_calls == []

    service = harness.service()
    entries = [{**entry, "confirmation_id": "pending-group"} for entry in _entries(item["log_ids"])]
    preview = _preview(service, entries)
    assert preview["can_execute"], preview
    failed_id = log_ids[-1]
    failed_file = assert_present(db.get_organize_log(failed_id))["file_id"]
    harness.cloud.fail_rename_ids.add(failed_file)
    receipt = service.run_batch("reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"])
    assert [row["log_id"] for row in receipt["completed"]] == log_ids[:-1]
    assert [row["log_id"] for row in receipt["failed"]] == [failed_id]
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert card["status"] == "pending" and not json.loads(card["result_json"] or "{}").get("_downstream")
    item, = client.post(query, json=selection).json()["items"]
    assert item["log_ids"] == []
    assert harness.cloud.files[failed_file]["parent_id"] == "source"

    completed = [dict(assert_present(db.get_organize_log(log_id))) for log_id in log_ids[:-1]]
    writes_after_partial = len(harness.cloud.write_calls)
    harness.cloud.fail_rename_ids.clear()
    retry = service.preview_reorganize(failed_id, **CANDIDATE)
    assert service._execute_reorganize(failed_id, "retry-failed-episode", retry["version"], retry)["success"]
    assert all(call[1] == failed_file for call in harness.cloud.write_calls[writes_after_partial:])
    assert [dict(assert_present(db.get_organize_log(log_id))) for log_id in log_ids[:-1]] == completed
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert card["status"] == "completed"
    result = json.loads(card["result_json"])
    assert (result["resolution"], result["moved"], result["organize_log_ids"]) == ("reorganized", 8, log_ids)
    assert result["_downstream"] == {
        "strm": "未启用", "media_refresh": "未触发", "partial": False, "error": "",
    }
    assert [assert_present(db.get_organize_log(log_id))["episode"] for log_id in log_ids] == list(range(1, 9))
    for log_id in log_ids:
        members = db.list_organize_log_items(log_id)
        assert len(members) == (2 if log_id == log_ids[0] else 1)
        for member in members:
            assert member["status"] == "success"
            remote = harness.cloud.files[member["file_id"]]
            assert (remote["parent_id"], remote["name"]) == (member["current_parent_id"], member["current_name"])


@pytest.mark.parametrize(("link_strm", "in_scope", "expected"), [
    (False, True, "未启用"),
    (True, False, "无变更"),
    (True, True, "启动失败"),
])
def test_log_correction_records_actual_strm_handoff_state(
    isolated_db, harness: _Harness, archive_rules, monkeypatch, link_strm, in_scope, expected,
):
    from app.modules import organize, organize_correction, scheduler

    archive_rules.clean_empty = archive_rules.notify_enabled = False
    archive_rules.link_strm = link_strm
    log_ids, _ = _pending_group(harness, 1)
    harness.cloud.directory_parents.update(source="0", archive="0")
    file_info = harness.cloud.file_info
    monkeypatch.setattr(harness.cloud, "file_info", lambda file_id: (
        GuangYaFile(file_id, harness.cloud.directory_names[file_id], True,
                    parent_id=harness.cloud.directory_parents[file_id])
        if file_id in harness.cloud.directories else file_info(file_id)
    ))
    monkeypatch.setattr(organize_correction, "configured_strm_source_plans", lambda: (
        [{"id": "archive" if in_scope else "unrelated", "name": "STRM"}], "",
    ))
    monkeypatch.setattr(organize, "get", lambda key, default="": {
        "GY_STRM_BASE_URL": "http://play.invalid", "STRM_ROOT": "/isolated-strm",
    }.get(key, default))
    trigger = Mock(return_value={"ok": False, "error": "调度器正在停止"})
    worker = Mock(trigger=trigger)
    monkeypatch.setattr(scheduler, "get_scheduler", lambda: worker)

    service = harness.service()
    log_id = log_ids[0]
    preview = service.preview_reorganize(log_id, **CANDIDATE)
    result = service._execute_reorganize(log_id, "handoff-receipt", preview["version"], preview)
    assert result["success"]
    confirmation = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert confirmation["status"] == "completed"
    downstream = json.loads(confirmation["result_json"])["_downstream"]
    assert downstream["strm"] == expected
    assert downstream["media_refresh"] == "未触发"
    assert downstream["partial"] is (expected == "启动失败")
    assert trigger.call_count == int(link_strm and in_scope)
    if expected == "启动失败":
        assert "调度器正在停止" in downstream["error"]
        assert "调度器正在停止" in "；".join(result["warnings"])


@pytest.fixture
def correction_strm_worker(archive_rules, harness: _Harness, monkeypatch, tmp_path: Path):
    from app.modules import organize, organize_correction, scheduler, strm

    archive_rules.link_strm = archive_rules.emby_refresh = True
    archive_rules.clean_empty = False
    sources = strm.plan_strm_sources([{"id": "archive", "name": "归档库"}], prefixes={"archive": ""})
    monkeypatch.setattr(organize_correction, "configured_strm_source_plans", lambda: (sources, ""))
    values = {"GY_STRM_BASE_URL": "http://play.invalid", "STRM_ROOT": str(tmp_path / "strm")}
    monkeypatch.setattr(organize, "get", lambda key, default="": values.get(key, default))
    monkeypatch.setattr(scheduler, "get", lambda key, default="": values.get(key, default))
    monkeypatch.setattr(scheduler, "get_int", lambda key, default=0: 0 if key == "STRM_SKIP_THRESHOLD_MB" else default)
    monkeypatch.setattr(scheduler, "get_bool", lambda key, *_args: key == "GY_ORGANIZE_EMBY_REFRESH")
    harness.cloud.add_directory("source", parent_id="0")
    harness.cloud.directory_parents.update(source="0", archive="0")
    file_info = harness.cloud.file_info
    monkeypatch.setattr(harness.cloud, "file_info", lambda file_id: (
        GuangYaFile(file_id, harness.cloud.directory_names[file_id], True,
                    parent_id=harness.cloud.directory_parents[file_id])
        if file_id in harness.cloud.directories else file_info(file_id)
    ))
    monkeypatch.setattr(scheduler, "sync_strm_incremental", lambda **kwargs:
                        strm.sync_strm_incremental(client=cast(GuangYaClient, harness.cloud), **kwargs))
    monkeypatch.setattr("app.modules.strm_metadata_worker.get_strm_metadata_worker", Mock())
    worker = scheduler.STRMScheduler()
    monkeypatch.setattr(worker, "_source_dirs", lambda: sources)
    monkeypatch.setattr(worker, "_video_exts", lambda: {"mkv"})
    monkeypatch.setattr(worker, "_metadata_exts", lambda: set())
    monkeypatch.setattr(worker, "_schedule_persisted_change_queue", Mock())
    monkeypatch.setattr(worker, "validate_config", lambda: "")
    monkeypatch.setattr(scheduler, "get_scheduler", lambda: worker)
    yield worker
    assert worker.stop(timeout=5)


def _correct_log(service: OrganizeCorrectionService, log_id: int, operation_token: str, *, episode: int | None = None) -> None:
    preview = service.preview_reorganize(log_id, **CANDIDATE, episode=episode)
    assert service._execute_reorganize(log_id, operation_token, preview["version"], preview)["success"]


@pytest.mark.parametrize("mode", ["invalid_config", "stop_before_claim"])
def test_correction_worker_settles_before_claim_failure(
    isolated_db, harness: _Harness, archive_rules, correction_strm_worker, monkeypatch, mode,
):
    from app.modules import scheduler

    archive_rules.notify_enabled = False
    log_ids, _ = _pending_group(harness, 1)
    worker = correction_strm_worker
    trigger = worker.trigger
    statuses = []

    def wait_until_settled(trigger_type, **options):
        if mode == "stop_before_claim":
            options["debounce_seconds"] = 30
        reply = trigger(trigger_type, **options)
        assert reply["ok"], reply
        if mode == "stop_before_claim":
            assert reply["queued"] and worker.stop(timeout=5)
        else:
            assert worker._run_released_event.wait(5)
        statuses.append(reply)
        return reply

    monkeypatch.setattr(worker, "trigger", wait_until_settled)
    if mode == "invalid_config":
        monkeypatch.setattr(worker, "validate_config", lambda: "配置已变化")
    _correct_log(harness.service(), log_ids[0], "early-worker-failure")
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert card["status"] == "completed"
    downstream = json.loads(card["result_json"])["_downstream"]
    assert downstream["strm"] == ("失败" if mode == "invalid_config" else "已停止")
    assert downstream["partial"] and "等待" not in downstream["media_refresh"]
    if mode == "invalid_config":
        run_id = statuses[0]["run_id"]
        run = assert_present(db.get_task_run(run_id))
        assert run["task_name"] == scheduler.TASK_NAME and run["status"] == "failed"
        assert json.loads(run["result"])["media_refresh_origin"]["completion"]["strm_status"] == "失败"


def test_correction_receipt_survives_persisted_strm_queue_recovery(
    isolated_db, harness: _Harness, archive_rules, correction_strm_worker, monkeypatch,
):
    from app.repositories import strm

    archive_rules.emby_refresh = archive_rules.notify_enabled = False
    log_ids, _ = _pending_group(harness, 1)
    worker = correction_strm_worker
    with monkeypatch.context() as queued:
        def persist_only(_trigger, **options):
            assert strm.enqueue_strm_change_targets(options["organize_changes"]) == 1
            return {"ok": True, "queued": True}

        queued.setattr(worker, "trigger", persist_only)
        _correct_log(harness.service(), log_ids[0], "persisted-strm-correction")
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert json.loads(card["result_json"])["_downstream"]["strm"] == "已排队"
    # 没有原 trigger 的任何内存参数，从队列领取并执行真实增量。
    result = worker.run_blocking("organize", sync_mode="fast")
    assert result["ok"] and result["stats"]["generated"] == 1
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert json.loads(card["result_json"])["_downstream"] == {
        "strm": "完成", "media_refresh": "未启用或无目标", "partial": False, "error": "",
    }


def test_correction_workers_update_original_multigroup_batch_after_delayed_refresh(
    isolated_db, harness: _Harness, archive_rules, correction_strm_worker, monkeypatch, tmp_path: Path,
):
    from app.modules import media_refresh_coordinator as refresh
    from app.modules import organize_confirmations, telegram_notification_center as tg
    from app.modules.telegram_notification_policy import NotificationTopic
    from app.notifier import TelegramSendResult
    from app.repositories.media_refresh_queue import claim_due_media_refreshes

    batch_id, chat_id = "a" * 32, "100"
    log_ids, payload = _pending_group(harness, 2, batch=batch_id, chat=chat_id)
    confirmation_repo.create_organize_confirmation(
        token="other-source", fingerprint="other-source", chat_id="200", source_name="Other",
        directory_path="/other/Series", expires_at="2099-01-01 00:00:00",
        payload={**payload, "source_dir_id": "other-source", "_confirmation_batch": "b" * 32},
    )
    second_log = _add_log(harness.cloud, "Series.S01E03.mkv", status="manual")
    second_file = assert_present(db.get_organize_log(second_log))["file_id"]
    second_snapshot = harness.cloud.files[second_file]
    with db.get_conn() as conn:
        conn.execute("UPDATE organize_log SET source_dir_id='source-config-b' WHERE id=?", (second_log,))
    confirmation_repo.create_organize_confirmation(
        token="second-group", fingerprint="second-group", chat_id=chat_id, source_name="incoming-b",
        directory_path="/incoming-b/Series", expires_at="2099-01-01 00:00:00",
        organize_task_id="original-task-b", payload={
            "_confirmation_batch": batch_id, "source_dir_id": "source-config-b", "organize_task_id": "original-task-b",
            "files": [{"file_id": second_file, **{key: second_snapshot[key] for key in ("name", "parent_id", "size", "etag")}}],
        },
    )
    archive_rules.notify_enabled = archive_rules.library_notify = True
    worker = correction_strm_worker
    trigger = worker.trigger
    execute = worker._execute_locked
    worker_threads = []
    runs = []

    def record_worker(*args):
        worker_threads.append(threading.current_thread())
        return execute(*args)

    def wait_for_worker(trigger_type, **options):
        assert options["selected_source_ids"] == ["archive"]
        worker._run_released_event.clear()
        result = trigger(trigger_type, **options)
        assert result["ok"], result
        assert worker._run_released_event.wait(5)
        thread = worker_threads[-1]
        thread.join(timeout=5)
        assert not thread.is_alive()
        runs.append(result["run_id"])
        return result

    monkeypatch.setattr(worker, "_execute_locked", record_worker)
    monkeypatch.setattr(worker, "trigger", wait_for_worker)
    monkeypatch.setattr(refresh, "get_media_refresh_coordinator", Mock())
    monkeypatch.setattr("app.services.clear_dashboard_cache", Mock())
    monkeypatch.setattr(OrganizeCorrectionService, "_notify_reorganize_result", lambda *_args: [])
    monkeypatch.setattr(tg, "_dispatch_stop", threading.Event())
    monkeypatch.setattr(tg, "allows_notification", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(tg, "wake_telegram_notification_dispatcher", Mock())
    send = Mock(return_value=TelegramSendResult(True, message_id=77))
    edit = Mock(return_value=TelegramSendResult(True, message_id=77))
    monkeypatch.setattr(tg, "send_event_result", send)
    monkeypatch.setattr(tg, "edit_event_result", edit)
    assert batch.publish_batch_summary(batch_id, chat_id=chat_id, deliver_now=True)

    def card(token):
        row = assert_present(confirmation_repo.get_organize_confirmation(token))
        return row["status"], json.loads(row["result_json"] or "{}")

    def delivery():
        while organize_confirmations._dispatch_due_confirmation_delivery():
            pass
        tg.drain_telegram_notifications()
        snapshot = assert_present(tg.get_notification_thread_snapshot(
            f"confirmation-batch:{batch_id}", topic=NotificationTopic.CONFIRMATION, chat_id=chat_id,
        ))
        assert snapshot.message_id == 77
        return snapshot.event.lifecycle["confirmation_batch"]

    delayed_started, release_delayed = threading.Event(), threading.Event()

    def delayed_failure(*_args, **_kwargs):
        delayed_started.set()
        assert release_delayed.wait(10)
        return {"ok": False, "fallback": "旧运行刷新失败"}

    service = harness.service()
    with media_refresh_providers("jellyfin"):
        _correct_log(service, log_ids[0], "old-first-episode")
        assert card("pending-group")[0] == "pending"
        coordinator = refresh.MediaRefreshCoordinator()
        first, = claim_due_media_refreshes(owner=coordinator._owner, force=True)
        delayed_client = Mock()
        delayed_client.refresh_for_paths.side_effect = delayed_failure
        monkeypatch.setattr(coordinator, "_client_for", lambda *_args: delayed_client)
        thread = threading.Thread(target=coordinator._process_group, args=(first,))
        thread.start()
        try:
            assert delayed_started.wait(5)
            _correct_log(service, log_ids[0], "new-first-episode", episode=4)
            archive_rules.emby_refresh = False
            _correct_log(service, second_log, "unrelated-second-group")
            interim = delivery()
            assert interim["progress"] == {"completed": 1, "pending": 1}
            assert card("second-group")[1]["_downstream"]["media_refresh"] == "未启用或无目标"
            archive_rules.emby_refresh = True
            _correct_log(service, log_ids[1], "second-episode")
            status, combined = card("pending-group")
            assert status == "completed"
            assert combined["_downstream"]["strm"] == "完成"
            assert "Jellyfin 已排队" in combined["_downstream"]["media_refresh"]
            assert delivery()["downstream"]["submitted"] == 1
        finally:
            release_delayed.set()
            thread.join(timeout=5)
            assert not thread.is_alive()

        old_run = assert_present(db.get_task_run(runs[0]))
        assert json.loads(old_run["result"])["media_refresh"] == {"Jellyfin": "failed"}
        assert card("pending-group")[1] == combined
        success_client = Mock()
        success_client.refresh_for_paths.return_value = {"ok": True, "succeeded_target_ids": ["series-1"]}
        monkeypatch.setattr(coordinator, "_client_for", lambda *_args: success_client)
        groups = claim_due_media_refreshes(owner=coordinator._owner, force=True)
        assert groups
        for group in groups:
            coordinator._process_group(group)
        result = card("pending-group")[1]
        assert result["_downstream"] == {
            "strm": "完成", "media_refresh": "Jellyfin 请求已受理", "partial": False, "error": "",
        }
    assert sorted(path.name for path in tmp_path.rglob("*.strm")) == [
        f"Selected Series.2024.S01E{episode:02}.strm" for episode in (2, 3, 4)
    ]
    assert delivery()["downstream"]["completed"] == 2
    assert card("other-source") == ("pending", {})
    assert send.call_count == 1
    assert edit.call_count >= 2
    assert all(call.kwargs["chat_id"] == chat_id and call.kwargs["message_id"] == 77 for call in edit.call_args_list)


@pytest.mark.parametrize(("channel", "mixed"), [
    pytest.param("web", False, id="web"),
    pytest.param("telegram", False, id="telegram"),
    pytest.param("web", True, id="mixed-failures"),
])
def test_unresolved_chapter_confirmation_can_be_corrected_from_original_group(
    channel, mixed, logs_api_client, harness: _Harness, archive_rules, chapter_tmdb, monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.agent import feature_gate
    from app.bot.handlers import _handle_organize_confirmation_callback
    from app.modules import (
        organize_confirmations,
        organize_correction,
        organize_tasks,
        telegram_notification_center,
    )
    from app.routes import logs_api

    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    archive_rules.small_file_mb = 0
    directory = CHAPTER_DIRECTORY
    filenames = [_chapter_name(1), "桃源暗鬼.S01E40.mkv" if mixed else _chapter_name(2)]
    log_ids = [_add_log(harness.cloud, name, status="manual", original_path=f"/incoming/{directory}")
               for name in filenames]
    originals = [dict(assert_present(db.get_organize_log(log_id))) for log_id in log_ids]
    files = [{"file_id": file_id, "season": None, "episode": episode,
              **{key: item[key] for key in ("name", "parent_id", "size", "etag")}}
             for episode, (file_id, item) in enumerate(harness.cloud.files.items(), 1)]
    if mixed:
        files[1].update(season=1, episode=40)

    def file_info(file_id):
        cloud = harness.cloud
        if file_id in cloud.directories:
            name = directory if file_id == "source" else cloud.directory_names[file_id]
            return GuangYaFile(file_id, name, True, parent_id=cloud.directory_parents[file_id] or "0")
        return _MemoryCloud.file_info(cloud, file_id)

    monkeypatch.setattr(harness.cloud, "file_info", file_info)
    monkeypatch.setattr(organize_confirmations, "GuangYaClient", lambda: harness.cloud)
    monkeypatch.setattr(organize_confirmations, "wake_confirmation_dispatcher", lambda: False)
    monkeypatch.setattr(feature_gate, "recognition_review_enabled", lambda: True)
    publish = Mock(return_value=telegram_notification_center.NotificationPublishResult(
        True, delivered=True, status="sent",
    ))
    monkeypatch.setattr(telegram_notification_center, "publish_notification_thread", publish)
    operations = []

    def accept(_name, _reference, callback, **_kwargs):
        operations.append(callback)
        return {"ok": True, "task_id": "chapter-operation"}

    manager = SimpleNamespace(start_operation=accept)
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(logs_api, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    monkeypatch.setattr(organize_tasks.Organizer, "trigger_post_actions", Mock())

    action, _skip = organize_confirmations.create_confirmation_actions({
        "source_dir_id": "source-config", "source_parent_id": "source", "directory": directory,
        "files": files, "candidates": [CHAPTER_CANDIDATE],
    }, archive_rules, source_name="incoming", chat_id="100", notification_suppressed=channel == "web")
    token = action.callback_data.split(":")[1]
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    single = f"/api/logs/organize/{log_ids[0]}/reorganize"
    later_season = chapter_tmdb["seasons"].pop()
    stale = client.post(f"{single}/preview", json=CHAPTER_CANDIDATE).json()
    assert stale["season"] == 1
    response = client.post(single, json={**CHAPTER_CANDIDATE, "operation_token": "stale-before-handoff",
                                        "expected_version": stale["version"], "preview_digest": stale["preview_digest"]})
    assert response.status_code == 200, response.text
    stale_operation = operations.pop()
    chapter_tmdb["seasons"].append(later_season)
    confirmations = "/api/logs/organize/confirmations"
    choices = {"entries": [{"confirmation_id": token, "candidate_index": 0}]}
    choice_preview = client.post(f"{confirmations}/preview", json=choices).json()
    submit_choice = {**choices, "digest": choice_preview["digest"]}
    bot = Mock()
    click = SimpleNamespace(id="click", data=action.callback_data, from_user=SimpleNamespace(id=9),
                            message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=77))
    if channel == "web":
        assert client.post(f"{confirmations}/submit", json=submit_choice).json()["accepted"] == 1
        assert organize_confirmations._dispatch_next_queued_confirmation()["ok"]
    else:
        _handle_organize_confirmation_callback(bot, click)
        bot.answer_callback_query.assert_called_once_with("click", "已开始确认整理")
    assert len(operations) == 1
    failure = "仍有 2 个文件无法完成安全规划" if mixed else "无法安全确定 TMDB 季号"
    with pytest.raises(DirectoryScrapeConflictError, match=failure):
        operations.pop()()
    assert harness.cloud.write_calls == []

    selection = {"confirmation_ids": [token], "include_correction_logs": True}
    item, = client.post(f"{confirmations}/query", json=selection).json()["items"]
    if mixed:
        assert item["status"] == "failed" and item["log_ids"] == []
        assert all(assert_present(db.get_organize_log(log_id))["status"] == "failed" for log_id in log_ids)
        assert not operations and item["execution"] is None
        return
    assert item["status"] == "pending" and item["log_ids"] == log_ids
    assert [dict(assert_present(db.get_organize_log(log_id))) for log_id in log_ids] == originals
    assert item["candidates"] == [] and not item["can_discover_candidates"]
    assert "纠正识别" in item["error"] and "季号" in item["error"]
    assert item["execution"] is None
    review = client.post(f"{confirmations}/review", json={"confirmation_ids": [token]}).json()
    assert (review["requested"], review["unavailable"]) == (0, 1)
    assert client.post(f"{confirmations}/submit", json=submit_choice).status_code == 400
    with pytest.raises(DirectoryScrapeConflictError, match="填写季号"):
        stale_operation()
    blocked_single = client.post(f"{single}/preview", json={**CHAPTER_CANDIDATE, "confirmation_id": token})
    assert blocked_single.status_code == 409 and "季号" in blocked_single.json()["error"]
    if channel == "telegram":
        event = publish.call_args.args[1]
        assert "纠正识别" in event.footer and "季号" in event.footer and not event.actions
        assert publish.call_args.kwargs["preferred_message_id"] == 77
        _handle_organize_confirmation_callback(bot, click)
        assert bot.answer_callback_query.call_args.kwargs["show_alert"]
        assert "纠正识别" in bot.answer_callback_query.call_args.args[1]
    assert not operations and not harness.cloud.write_calls

    entries = [{**entry, "confirmation_id": token} for entry in _entries(log_ids)]
    batch = "/api/logs/organize/batch"
    body = {"action": "reorganize", "entries": entries,
            "candidate": {**CHAPTER_CANDIDATE, "season": 2}}
    blocked = client.post(f"{batch}/preview", json={**body, "candidate": CHAPTER_CANDIDATE}).json()
    assert not blocked["can_execute"] and "季号" in blocked["errors"][0]["error"]
    preview = client.post(f"{batch}/preview", json=body).json()
    assert preview["can_execute"], preview
    assert [(row["season"], row["episode"]) for row in preview["items"]] == [(2, 1), (2, 2)]
    assert harness.cloud.write_calls == []
    accepted = client.post(batch, json={**body, "preview_digest": preview["preview_digest"]})
    assert accepted.status_code == 200, accepted.text
    assert operations.pop()()["success"]
    write_count = len(harness.cloud.write_calls)
    assert client.post(batch, json={**body, "preview_digest": preview["preview_digest"]}).status_code == 409
    assert not operations and len(harness.cloud.write_calls) == write_count
    row = assert_present(confirmation_repo.get_organize_confirmation(token))
    assert row["status"] == "completed"
    result = json.loads(row["result_json"])
    assert (result["resolution"], result["moved"], result["organize_log_ids"]) == ("reorganized", 2, log_ids)
    assert {record["name"] for record in harness.cloud.files.values()} == {
        row["file_name"] for row in preview["items"]
    }
    if channel == "telegram":
        assert organize_confirmations._dispatch_due_confirmation_delivery(token)
        assert publish.call_args.args[1].title == "✅ Web 重新整理完成"
        assert publish.call_args.kwargs["preferred_message_id"] == 77
        assert not organize_confirmations._dispatch_due_confirmation_delivery(token)
        assert publish.call_count == 3


def test_direct_web_chapter_correction_requires_proof_or_an_explicit_season(
    logs_api_client, harness: _Harness, chapter_tmdb,
):
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    source_path = f"/incoming/{CHAPTER_DIRECTORY}"
    pending = _add_log(harness.cloud, _chapter_name(9), original_path=source_path, status="failed")
    assert db.update_organize_log(pending, season=1, episode=9)
    url = f"/api/logs/organize/{pending}/reorganize/preview"
    blocked = client.post(url, json=CHAPTER_CANDIDATE)
    assert blocked.status_code == 409 and "填写季号" in blocked.json()["error"]
    explicit = client.post(url, json={**CHAPTER_CANDIDATE, "season": 2}).json()
    assert (explicit["season"], explicit["episode"]) == (2, 9)

    confirmed = _add_log(
        harness.cloud, _chapter_name(10), original_path=source_path, status="failed",
        release_parse={"manual_position": {"version": 1, "source": "manual_correction", "season": 2, "episode": 10}},
    )
    previous = client.post(f"/api/logs/organize/{confirmed}/reorganize/preview", json=CHAPTER_CANDIDATE).json()
    assert (previous["season"], previous["episode"]) == (2, 10)
    ordinary = _add_log(harness.cloud, _chapter_name(11, CHAPTER_CANDIDATE["title"]), status="failed")
    ordinary_preview = client.post(f"/api/logs/organize/{ordinary}/reorganize/preview", json=CHAPTER_CANDIDATE).json()
    assert (ordinary_preview["season"], ordinary_preview["episode"]) == (1, 11)

    db.add_organize_log(
        "guangya", source_path, "/archive/Season 2/桃源暗鬼.S02E08.mp4", "history-episode-8", "success",
        CHAPTER_CANDIDATE["tmdb_id"], provider="tmdb", media_type="tv", operation_type="reorganize",
        original_name=_chapter_name(8), season=2, episode=8,
        release_parse={"manual_position": {"version": 1, "source": "manual_correction", "season": 2, "episode": 8}},
    )
    inferred = client.post(url, json=CHAPTER_CANDIDATE).json()
    assert (inferred["season"], inferred["episode"], inferred["manual_position"]) == (2, 9, None)
    assert not harness.cloud.write_calls


def test_pending_log_handoff_is_bounded_across_selected_tokens_and_pages(
    isolated_db, harness: _Harness,
):
    log_ids, payload = _pending_group(harness, 1)
    large_group = {**payload, "files": [
        {**payload["files"][0], "file_id": f"large-{index}"} for index in range(50)
    ], "companions": []}
    confirmation_repo.create_organize_confirmation(
        token="large-group", fingerprint="large-group", chat_id="", source_name="incoming",
        directory_path="/incoming/Large", payload=large_group, expires_at="2099-01-01 00:00:00",
    )
    assert confirmation_repo.query_organize_confirmations(
        tokens=["pending-group"], include_correction_logs=True,
    )["log_ids"] == {
        "pending-group": log_ids,
    }
    second_page = confirmation_repo.query_organize_confirmations(
        tokens=["pending-group", "large-group"], page=2, page_size=1, include_correction_logs=True,
    )
    assert second_page["rows"][0]["token"] == "pending-group"
    assert second_page["log_ids"] == {}
    oversized_selection = ["pending-group", *(f"missing-{index}" for index in range(50))]
    assert confirmation_repo.query_organize_confirmations(
        tokens=oversized_selection, include_correction_logs=True,
    )["log_ids"] == {}


@pytest.mark.parametrize("change", ["newer_card", "rescan", "legacy_same_second", "updated_after",
                                     "wrong_source", "missing_companion", "etag_changed"])
def test_pending_group_handoff_rejects_incomplete_or_stale_original_logs(
    isolated_db, harness: _Harness, monkeypatch: pytest.MonkeyPatch, change,
):
    from app.modules.organize_confirmation_batches import list_confirmations

    monkeypatch.setattr(db, "now", lambda: "2026-01-01 00:00:00")
    log_ids, payload = _pending_group(harness, 2)
    last_file = payload["files"][-1]
    if change == "newer_card":
        confirmation_repo.create_organize_confirmation(
            token="newer-card", fingerprint="different-snapshot", chat_id="", source_name="incoming",
            directory_path="/incoming/Series", payload={**payload, "files": [last_file], "companions": []},
            expires_at="2099-01-01 00:00:00",
        )
        confirmation_repo.update_organize_confirmation("newer-card", status="queued")
    elif change == "rescan":
        _add_log(harness.cloud, last_file["name"], log_file_id=last_file["file_id"], status="manual")
    elif change == "legacy_same_second":
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_confirmations SET payload_json=? WHERE token='pending-group'", (json.dumps(payload),))
    elif change == "updated_after":
        monkeypatch.setattr(db, "now", lambda: "2026-01-01 00:00:01")
        db.update_organize_log(log_ids[-1], error="同期日志发生了更新")
    elif change == "wrong_source":
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_log SET source_dir_id='another-source' WHERE id=?", (log_ids[-1],))
    elif change == "missing_companion":
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_log_items WHERE log_id=? AND role='subtitle'", (log_ids[0],))
    else:
        member, = db.list_organize_log_items(log_ids[-1])
        db.update_organize_log_item(member["id"], etag="different-etag")
    item, = list_confirmations(
        confirmation_ids=["pending-group"], status="all", include_correction_logs=True,
    )["items"]
    assert item["status"] == ("expired" if change == "newer_card" else "pending")
    assert item["log_ids"] == []
    assert harness.cloud.write_calls == []


def test_batch_api_requires_auth_accepts_preview_and_rejects_legacy_implicit_request(
    logs_api_client, harness: _Harness,
):
    client = logs_api_client
    entries = _entries([
        _add_log(harness.cloud, "Series.S01E01.mkv"),
        _add_log(harness.cloud, "Series.S01E02.mkv"),
    ])
    url = "/api/logs/organize/batch"
    body = {"action": "reorganize", "entries": entries, "candidate": CANDIDATE}
    unauthorized = client.post(f"{url}/preview", json=body)
    assert unauthorized.status_code in {401, 403}

    assert client.post("/__test/login").status_code == 200
    response = client.post(f"{url}/preview", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["can_execute"] is True
    assert response.json()["preview_digest"]

    legacy = client.post(url, json={"action": "reorganize", "entries": entries})
    assert legacy.status_code == 400, legacy.text
    assert "候选" in legacy.json().get("error", "") or "预览" in legacy.json().get("error", "")

    assert harness.services
    assert all(service._closed for service in harness.services)
    assert harness.cloud.write_calls == []


def test_single_web_correction_requires_episode_before_retry(
    logs_api_client, harness: _Harness, archive_rules, monkeypatch,
):
    from app.clients.tmdb import TMDBClient
    from app.modules import organize_correction, organize_tasks

    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    monkeypatch.setattr(TMDBClient, "detail", lambda self, tmdb_id, media_type: {
        "id": int(tmdb_id), "name": "Selected Series", "first_air_date": "2024-01-01",
        "seasons": [{"season_number": 2, "episode_count": 8}],
    })
    scraper = TMDBScraper()
    monkeypatch.setattr(harness, "scraper", scraper)
    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    manager = organize_tasks.OrganizeTaskManager()
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)

    filename = "Series.S02.mkv"
    log_id = _add_log(harness.cloud, filename, status="failed")
    original = harness.cloud.files["file-1"]["path"]
    content = original.read_bytes()
    sibling = harness.cloud.add_file("sibling", "Series.S02E04.mkv")
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    url = f"/api/logs/organize/{log_id}/reorganize"
    before = dict(assert_present(db.get_organize_log(log_id)))
    blocked = client.post(f"{url}/preview", json=CANDIDATE)
    assert blocked.status_code == 400, blocked.text
    assert "集号" in blocked.json()["error"]
    stale = client.post(url, json={
        **CANDIDATE, "operation_token": "old-preview", "expected_version": before["version"],
        "preview_digest": "obsolete",
    })
    assert stale.status_code == 400 and "集号" in stale.json()["error"]
    assert dict(assert_present(db.get_organize_log(log_id))) == before
    assert not harness.cloud.write_calls

    candidate = {**CANDIDATE, "episode": 3}
    preview = client.post(f"{url}/preview", json=candidate).json()
    assert (preview["season"], preview["episode"]) == (2, 3)
    accepted = client.post(url, json={
        **candidate, "operation_token": "correct-episode", "expected_version": preview["version"],
        "preview_digest": preview["preview_digest"],
    })
    assert accepted.status_code == 200, accepted.text
    assert manager.shutdown(timeout=5)
    receipt = assert_present(manager.task_result(accepted.json()["task_id"]))
    assert receipt["result"]["success"], receipt
    row = assert_present(db.get_organize_log(log_id))
    assert (row["status"], row["season"], row["episode"]) == ("success", 2, 3)
    target = harness.cloud.directories["archive"] / preview["target_path"] / preview["file_name"]
    assert "S02E03" in target.name and target.name == row["current_name"]
    assert target.read_bytes() == content and not original.exists()
    assert sibling.is_file()


def test_single_web_confirmation_binds_the_preview_through_execution(
    logs_api_client, harness: _Harness, archive_rules, monkeypatch: pytest.MonkeyPatch,
):
    from app.modules import organize_correction, organize_tasks

    manager = organize_tasks.OrganizeTaskManager()
    operations = []

    def accept(operation, reference, callback, **kwargs):
        operations.append(callback)
        return {"ok": True, "task_id": "correction-task"}

    monkeypatch.setattr(manager, "start_operation", accept)
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    archive_rules.year_split = False
    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    with monkeypatch.context() as clock:
        clock.setattr(db, "now", lambda: "2026-01-01 00:00:00")
        [log_id], _ = _pending_group(harness, 1)
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    url = f"/api/logs/organize/{log_id}/reorganize"
    old = client.post(f"{url}/preview", json=CANDIDATE).json()

    def submit(preview, token, **changes):
        return client.post(url, json={
            **CANDIDATE, "operation_token": token, "expected_version": preview["version"],
            "preview_digest": preview["preview_digest"], **changes,
        })

    assert submit(old, "missing", preview_digest="").status_code == 409
    archive_rules.year_split = True
    response = submit(old, "stale")
    assert response.status_code == 409 and "重新预览" in response.json()["error"]
    assert not operations and not harness.cloud.write_calls

    fresh = client.post(f"{url}/preview", json=CANDIDATE).json()
    assert fresh["target_path"] != old["target_path"]
    assert submit(fresh, "changed-position", season=2).status_code == 409
    assert submit(fresh, "accepted").status_code == 200 and len(operations) == 1
    archive_rules.year_split = False
    with pytest.raises(ValueError, match="整理规则已变化"):
        operations.pop()()
    assert not harness.cloud.write_calls

    archive_rules.year_split = True
    assert submit(fresh, "reconfirmed").status_code == 200 and len(operations) == 1
    assert operations.pop()()["success"]
    saved = assert_present(db.get_organize_log(log_id))
    assert saved["new_path"] == f"{fresh['target_path']}/{fresh['file_name']}"
    card = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert card["status"] == "completed"
    assert json.loads(card["result_json"])["organize_log_ids"] == [log_id]


@pytest.mark.parametrize("transition", ["rescan", "queue", "skip"])
def test_old_confirmation_cannot_be_used_after_other_entry_changes_ownership(
    logs_api_client, harness: _Harness, transition,
):
    [log_id], payload = _pending_group(harness, 1)
    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    url = f"/api/logs/organize/{log_id}"
    selection = {"confirmation_id": "pending-group"}
    assert client.get(url, params=selection).status_code == 200
    body = {**CANDIDATE, **selection}
    response = client.post(f"{url}/reorganize/preview", json=body)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["confirmation_id"] == "pending-group"

    latest_id = None
    if transition == "rescan":
        member = payload["files"][0]
        latest_id = _add_log(harness.cloud, member["name"], log_file_id=member["file_id"], status="manual")
        confirmation_repo.create_organize_confirmation(
            token="new-card", fingerprint="pending-group", chat_id="", source_name="incoming",
            directory_path="/incoming/Series", payload=payload, expires_at="2099-01-01 00:00:00",
        )
        assert client.get(f"/api/logs/organize/{latest_id}", params={"confirmation_id": "new-card"}).status_code == 200
    elif transition == "queue":
        confirmation_repo.claim_organize_confirmation("pending-group", chat_id="", selected_index=0)
    else:
        confirmation_repo.cancel_organize_confirmation("pending-group", chat_id="", resolution="skipped")
    assert client.get(url, params=selection).status_code == 409
    assert client.post(f"{url}/recognition/search", json=body).status_code == 409
    assert client.post(f"{url}/reorganize/preview", json=body).status_code == 409
    response = client.post(f"{url}/reorganize", json={
        **body, "operation_token": "old-card", "expected_version": preview["version"],
        "preview_digest": preview["preview_digest"],
    })
    assert response.status_code == 409, response.text
    with pytest.raises(DirectoryScrapeConflictError, match="待确认组"):
        harness.service()._execute_reorganize(log_id, "stale-worker", preview["version"], preview)
    assert assert_present(db.get_organize_log(log_id))["status"] == ("skipped" if transition == "skip" else "manual")
    assert harness.cloud.write_calls == []
    if latest_id is not None:
        assert assert_present(db.get_organize_log(latest_id))["status"] == "manual"
        assert assert_present(confirmation_repo.get_organize_confirmation("new-card"))["status"] == "pending"


def test_claimed_correction_excludes_rescan_confirm_and_skip(
    isolated_db, harness: _Harness, archive_rules, monkeypatch: pytest.MonkeyPatch,
):
    [log_id], payload = _pending_group(harness, 1)
    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    original = dict(assert_present(confirmation_repo.get_organize_confirmation("pending-group")))
    service = harness.service()
    preview = service.preview_reorganize(log_id, **CANDIDATE, confirmation_id="pending-group")
    provider_move = harness.cloud.move
    observed = []

    def move(ids, target):
        if not observed:
            observed.append(assert_present(db.get_organize_log(log_id))["status"])
            with pytest.raises(ValueError, match="正在纠正"):
                confirmation_repo.create_organize_confirmation(
                    token="new-card", fingerprint="pending-group", chat_id="", source_name="incoming",
                    directory_path="/incoming/Series", payload=payload, expires_at="2099-01-01 00:00:00",
                )
            with pytest.raises(ValueError, match="正在纠正"):
                confirmation_repo.claim_organize_confirmation("pending-group", chat_id="", selected_index=0)
            with pytest.raises(ValueError, match="正在纠正"):
                confirmation_repo.cancel_organize_confirmation("pending-group", chat_id="", resolution="skipped")
            assert confirmation_repo.get_organize_confirmation("new-card") is None
            assert dict(assert_present(confirmation_repo.get_organize_confirmation("pending-group"))) == original
        provider_move(ids, target)

    monkeypatch.setattr(harness.cloud, "move", move)
    assert service._execute_reorganize(log_id, "active-correction", preview["version"], preview)["success"]
    assert observed == ["reorganizing"]
    assert assert_present(confirmation_repo.get_organize_confirmation("pending-group"))["status"] == "completed"


def test_bound_batch_cannot_convert_only_part_of_a_pending_group(isolated_db, harness: _Harness):
    log_ids, _ = _pending_group(harness, 3)
    entries = [{**entry, "confirmation_id": "pending-group"} for entry in _entries(log_ids)]
    service = harness.service()
    with pytest.raises(DirectoryScrapeConflictError, match="完整媒体组"):
        service.preview_batch(entries[:2], CANDIDATE)
    preview = service.preview_batch(entries, CANDIDATE)
    assert preview["can_execute"], preview
    assert [item["confirmation_id"] for item in preview["items"]] == ["pending-group"] * 3
    assert harness.cloud.write_calls == []


@pytest.mark.parametrize(("filenames", "bound", "can_execute"), [
    (("Series.2023.S01E01.mkv", "Series.2024.S02E01.mkv"), True, True),
    (("Series.2023.S01E01.mkv", "Series.2024.S02E01.mkv"), False, False),
    (("Series.2001.S01E01.mkv", "Series.2020.S01E02.mkv"), True, False),
    (("Series.2023.S01E01.{tmdb-101}.mkv", "Series.2024.S02E01.{tmdb-202}.mkv"), True, False),
    (("Series.2023.S01E01.mkv", "Another.Series.2024.S02E01.mkv"), True, False),
], ids=["original-group", "unbound", "same-season-remake", "conflicting-ids", "different-title"])
def test_cross_year_tv_correction_requires_original_series_group(
    logs_api_client, harness: _Harness, archive_rules, filenames, bound, can_execute,
):
    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    ids, _ = _pending_group(harness, 2, filenames=filenames)
    assert logs_api_client.post("/__test/login").status_code == 200
    endpoint = "/api/logs/organize"
    frozen = logs_api_client.post(endpoint + "/confirmations/query", json={
        "confirmation_ids": ["pending-group"], "status": "all", "include_correction_logs": True,
    }).json()["items"][0]
    assert frozen["log_ids"] == ids
    entries = [
        {**entry, **({"confirmation_id": "pending-group"} if bound else {})}
        for entry in _entries(ids)
    ]
    response = logs_api_client.post(endpoint + "/batch/preview", json={
        "action": "reorganize", "entries": entries, "candidate": CANDIDATE,
    })
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["can_execute"] is can_execute, preview
    assert not harness.cloud.write_calls
    if not can_execute:
        assert {item["log_id"] for item in preview["errors"]} == set(ids)
        return
    assert [(item["season"], item["episode"]) for item in preview["items"]] == [(1, 1), (2, 1)]
    result = harness.service().run_batch(
        "reorganize", entries, candidate=CANDIDATE, preview_digest=preview["preview_digest"],
    )
    assert [row["log_id"] for row in result["completed"]] == ids
    assert not result["failed"]
    row = assert_present(confirmation_repo.get_organize_confirmation("pending-group"))
    assert row["status"] == "completed"
    assert json.loads(row["result_json"])["organize_log_ids"] == ids


@pytest.mark.parametrize(("chapter", "season"), [("黎明王朝篇前传", 1), ("黎明王朝篇", 2), ("", 1)])
def test_web_correction_previews_and_archives_the_matched_official_chapter(
    logs_api_client, harness: _Harness, archive_rules, monkeypatch: pytest.MonkeyPatch, chapter, season,
):
    from app.modules import organize_correction, organize_tasks

    archive_rules.clean_empty = archive_rules.link_strm = archive_rules.notify_enabled = False
    detail = {
        "id": 4242, "name": "赭海纪行", "original_name": "赭海纪行", "original_language": "zh",
        "first_air_date": "2024-01-01", "origin_country": ["CN"], "genres": [],
        "seasons": [
            {"season_number": 1, "name": "黎明王朝篇前传", "episode_count": 12},
            {"season_number": 2, "name": "黎明王朝篇", "episode_count": 12},
        ],
    }
    monkeypatch.setattr(TMDBScraper, "get_detail", lambda self, *_args, **_kwargs: detail)
    monkeypatch.setattr(TMDBScraper, "get_detail_with_credits", lambda self, *_args, **_kwargs: detail)
    monkeypatch.setattr(TMDBScraper, "confirm", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(harness, "scraper", TMDBScraper())
    filename = f"{' '.join(filter(None, (detail['name'], chapter)))} - 03.mkv"
    log_id = _add_log(harness.cloud, filename, original_path="/incoming/赭海纪行", log_file_id="video")

    client = logs_api_client
    assert client.post("/__test/login").status_code == 200
    endpoint = f"/api/logs/organize/{log_id}/reorganize"
    candidate = {"tmdb_id": "4242", "media_type": "tv"}
    response = client.post(f"{endpoint}/preview", json=candidate)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert (preview["season"], preview["episode"]) == (season, 3)
    assert preview["target_path"].endswith(f"/Season {season}")
    assert harness.cloud.write_calls == []

    manager = Mock()
    callbacks = []

    def enqueue(_name, _reference, callback, **_kwargs):
        callbacks.append(callback)
        return {"ok": True, "task_id": "chapter-correction-task"}

    manager.start_operation.side_effect = enqueue
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", harness.service)
    confirmed = client.post(endpoint, json={
        **candidate, "operation_token": "chapter-correction", "expected_version": preview["version"],
        "preview_digest": preview["preview_digest"],
    })
    assert confirmed.status_code == 200, confirmed.text
    execute, = callbacks
    assert execute()["success"]
    video = harness.cloud.files["video"]
    assert harness.cloud.directory_names[video["parent_id"]] == f"Season {season}"
    assert f"S{season:02}E03" in video["name"]
    log = assert_present(db.get_organize_log(log_id))
    assert (log["status"], log["season"], log["episode"]) == ("success", season, 3)
