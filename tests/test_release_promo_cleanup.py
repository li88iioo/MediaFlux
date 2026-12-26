"""已归档发行目录的推广残留收尾；使用临时 SQLite 与内存云盘。"""

import hashlib
import json
import socket
from dataclasses import replace
from typing import cast
from unittest.mock import Mock

import pytest

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.clients.tmdb import TMDBClient
from app.modules.directory_scrape import FixedMatchScraper
from app.modules.organize import Organizer, OrganizeRules
from app.modules.organize_confirmations import _cleanup_confirmed_source
from app.modules.scraper import MatchResult, TMDBScraper
from tests.support import PagedDirectoryTestMixin, isolated_test_database


PROMO_STEM = "【更多无水印高品质资源请访问 www.Butailing.com】" * 2
PROMO_FILES = {"DOC": 296080, "MKV": 636976, "MP4": 296080}


class ReleaseDrive(PagedDirectoryTestMixin):
    supports_guarded_empty_directory_delete = True

    def __init__(self):
        self.live: dict[str, GuangYaFile] = {}
        self.recycled: list[str] = []
        self.moves: list[tuple[str, str]] = []
        for directory in ("source", "archive", "other"):
            self.add(directory, "0", directory, is_dir=True)

    def add(self, file_id, parent_id, name, size=0, *, is_dir=False):
        self.live[file_id] = GuangYaFile(
            file_id, name, is_dir, size, f"etag-{file_id}", parent_id, updated_at=100,
        )

    def release(self, directory):
        self.add(directory, "source", directory, is_dir=True)
        for extension, size in PROMO_FILES.items():
            self.add(f"{directory}-{extension}", directory, f"{PROMO_STEM}.{extension}", size)

    def list_dir(self, directory_id):
        return [replace(item) for item in self.live.values() if item.parent_id == directory_id]

    def file_info(self, file_id):
        return replace(self.live[file_id]) if file_id in self.live else None

    def create_dir(self, name, parent_id):
        file_id = f"dir-{len(self.live)}"
        self.add(file_id, parent_id, name, is_dir=True)
        return file_id

    def move(self, file_ids, parent_id):
        for file_id in file_ids:
            self.live[file_id].parent_id = parent_id
            self.moves.append((file_id, parent_id))
        return True

    def rename(self, file_id, name):
        self.live[file_id].name = name
        return True

    def _recycle(self, file_id):
        item = self.live.pop(file_id)
        self.live[item.parent_id].updated_at += 1
        self.recycled.append(file_id)

    def delete(self, file_ids):
        for file_id in file_ids:
            assert not self.live[file_id].is_dir, "目录必须走带空目录条件的回收"
            self._recycle(file_id)
        return True

    def delete_empty_directory(self, file_id, *, expected_etag="", expected_updated_at=0):
        directory = self.live[file_id]
        assert directory.is_dir and not self.list_dir(file_id)
        assert expected_etag or expected_updated_at
        assert not expected_etag or expected_etag == directory.etag
        assert not expected_updated_at or expected_updated_at == directory.updated_at
        self._recycle(file_id)
        return True


@pytest.fixture
def drive():
    with isolated_test_database():
        yield ReleaseDrive()


@pytest.fixture
def organizer(drive):
    # 所有待扫描视频都低于小文件阈值，无需调用识别服务。
    instance = Organizer(client=cast(GuangYaClient, drive), scraper=cast(TMDBScraper, object()))
    try:
        yield instance
    finally:
        instance.close()


def record_episode(drive, directory, episode, *, source="source", status="success", operation_token=""):
    """按整理成功主链路的形状写入主日志、video 明细及归档位置。"""
    file_id = f"episode-{episode}"
    name = f"示例剧.S01E{episode:02d}.mkv"
    target = "archive" if status == "success" else directory
    if status == "success":
        drive.add(file_id, target, name, 800_000_000)
    with db.get_conn() as conn:
        log_id = db.add_organize_log(
            "guangya", f"/{directory}/{name}", f"/archive/{name}" if status == "success" else "",
            file_id, status, "123", source_dir_id=source, original_parent_id=directory,
            original_name=name, current_parent_id=target, current_name=name, target_parent_id="archive",
            media_type="tv", title="示例剧", season=1, episode=episode, operation_token=operation_token, _conn=conn,
        )
        db.add_organize_log_items(log_id, [{
            "file_id": file_id, "role": "video", "original_parent_id": directory,
            "original_name": name, "current_parent_id": target, "current_name": name,
            "target_parent_id": "archive", "target_name": name, "status": status,
            "size": 800_000_000, "etag": f"etag-{file_id}",
        }], _conn=conn)
    if operation_token:
        db.mark_organize_logs_confirmation_actor(operation_token, "human")


def clean(organizer, directories, *, cancel_check=None):
    return organizer._clean_empty_dirs_report(
        [(directory, 1) for directory in directories], protected_source_ids={"source", "archive"},
        release_source_id="source", cancel_check=cancel_check,
    )


def test_five_release_directories_recycle_all_fifteen_files_then_empty_directories(drive, organizer):
    directories = [f"release-{n}" for n in range(5)]
    for directory in directories:
        drive.release(directory)
    for episode in range(1, 9):
        record_episode(drive, directories[(episode - 1) % 5], episode)

    expected = set(directories) | {
        f"{directory}-{ext}" for directory in directories for ext in PROMO_FILES
    }
    report = clean(organizer, directories)

    assert report["cleaned"] == 5
    assert report["promo_files_recycled"] == 15
    assert report["delete_failures"] == 0
    assert sorted(drive.recycled) == sorted(expected)
    assert {item.file_id for item in drive.list_dir("archive")} == {f"episode-{n}" for n in range(1, 9)}
    audits = db.list_organize_delete_audits()
    assert all(row["status"] == "success" for row in audits)
    assert sorted(row["file_id"] for row in audits) == sorted(expected)


def test_generic_empty_cleanup_and_disabled_organize_preserve_old_residue_until_enabled_rerun(drive, organizer):
    drive.release("old")
    record_episode(drive, "old", 1)
    drive.add("ordinary-empty", "source", "空目录", is_dir=True)
    assert organizer.clean_empty_dirs("source") == 1
    assert drive.recycled == ["ordinary-empty"]

    rules = OrganizeRules(target_dir_id="archive", clean_empty=False, notify_enabled=False, link_strm=False)
    _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
    assert stats["failed"] == stats["moved"] == 0
    assert drive.recycled == ["ordinary-empty"]

    # 新任务只有旧日志能证明归档；当前扫描中已无可整理的正片。
    rules.clean_empty = True
    for expected_count in (3, 0):
        _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
        assert stats["failed"] == stats["moved"] == 0
        assert stats.get("promo_files_recycled", 0) == expected_count
        assert sorted(drive.recycled) == sorted(["ordinary-empty", "old", "old-DOC", "old-MKV", "old-MP4"])
        assert [item.file_id for item in drive.list_dir("archive")] == ["episode-1"]


def test_large_release_ads_require_exact_content_and_preserve_mixed_directories(drive, organizer, monkeypatch):
    size = 15_089_802
    gcid = "A" * 40
    from app.modules.organize_scan import _RELEASE_PROMO_SIGNATURES

    monkeypatch.setitem(_RELEASE_PROMO_SIGNATURES, "mp4", {
        "b8f961d6f6844c4b3d2fafdaa7e3f0f5dd4f118ac41aa18ca4f2030d39dffa30",
    })
    for episode, directory in enumerate(("settled", "mixed", "unproven"), start=1):
        drive.add(directory, "source", directory, is_dir=True)
        drive.add(directory + "-clip", directory, "同一短片的另一发行名.MP4", size)
        drive.live[directory + "-clip"].etag = gcid.lower()
        if directory != "unproven":
            record_episode(drive, directory, episode)
    drive.add("different-content", "mixed", "社 區 最 新 情 報.mp4", size)
    drive.live["different-content"].etag = "B" * 40
    drive.add("wrong-size", "mixed", "同名.mp4", size - 1)
    drive.live["wrong-size"].etag = gcid
    drive.add("no-fingerprint", "mixed", "社区情报.mp4", size)
    drive.live["no-fingerprint"].etag = ""

    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, small_file_mb=80, link_strm=False)
    _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
    assert stats.get("promo_files_recycled", 0) == 1 and stats["empty_dirs_cleaned"] == 1
    assert drive.recycled == ["settled-clip", "settled"]
    assert stats["skipped"] == 3
    assert any("缺少正片入库或同版本回收记录" in reason for reason in stats["empty_dir_cleanup_reasons"])
    assert len(drive.list_dir("mixed")) == 4 and len(drive.list_dir("unproven")) == 1
    _, again = organizer.organize("source", rules, dry_run=False, post_actions=False)
    assert again.get("promo_files_recycled", 0) == again["empty_dirs_cleaned"] == 0
    assert drive.recycled == ["settled-clip", "settled"]


def test_verified_promotion_companions_require_matching_type_content_size_and_entire_directory(
    drive, organizer, monkeypatch,
):
    from app.modules.organize_scan import _RELEASE_PROMO_SIGNATURES

    files = {"mp4": 11_057_812, "url": 44, "html": 145, "txt": 136}
    for index, (ext, size) in enumerate(files.items()):
        content = "ABCD"[index] * 40
        digest = hashlib.sha256(f"{content}:{size}".encode()).hexdigest()
        monkeypatch.setitem(_RELEASE_PROMO_SIGNATURES, ext, {digest})
    for n, folder in enumerate(("clip", "page", "extra", "different", "renamed", "truncated"), 1):
        drive.add(folder, "source", folder, is_dir=True)
        record_episode(drive, folder, n)
        for index, (ext, size) in enumerate(files.items()):
            if (folder == "page") == (index < 2):
                continue
            key = f"{folder}-{ext}"
            drive.add(key, folder, "推广附件." + ext.upper(), size)
            drive.live[key].etag = "abcd"[index] * 40
    drive.add("original-photo", "extra", "folder.jpg", 200)
    drive.live["different-url"].etag = "e" * 40
    drive.live["renamed-url"].name = "随片说明.txt"
    drive.live["truncated-url"].size -= 1

    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, small_file_mb=80, link_strm=False)
    _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
    assert stats["promo_files_recycled"] == 4 and stats["empty_dirs_cleaned"] == 2
    assert set(drive.recycled) == {"clip", "clip-mp4", "clip-url", "page", "page-html", "page-txt"}
    assert len(drive.list_dir("archive")) == 6


def test_known_996gg_release_promo_requires_content_and_settled_video(drive, organizer, monkeypatch):
    from app.modules.organize_scan import _RELEASE_PROMO_SIGNATURES

    name = "18+游戏大全(996gg.cc)-七龍珠H版-三國志H版-三國群淫傳等.mp4"
    size = 2_001_226
    # 不在仓库中保存真实网盘内容 ID，用合成 ID 回放同名异内容和改名场景。
    gcid = "a" * 40
    signature = hashlib.sha256(f"{gcid.upper()}:{size}".encode()).hexdigest()
    monkeypatch.setitem(_RELEASE_PROMO_SIGNATURES, "mp4", {signature})
    for n, (key, title, length, content) in enumerate((
        ("promo", name, size, gcid),
        ("copy", name.replace(".mp4", " (1).MP4"), size, gcid),
        ("different", name, size, "b" * 40),
        ("unknown", name, size, ""),
        ("large", name, 3_404_349_297, gcid),
        ("unverified", name, size, gcid),
    )):
        drive.add(key, "source", key, is_dir=True)
        drive.add(key + "-file", key, title, length)
        drive.live[key + "-file"].etag = content
        if key != "unverified":
            record_episode(drive, key, n + 1)

    report = clean(organizer, [item.file_id for item in drive.list_dir("source")])
    assert report["promo_files_recycled"] == report["cleaned"] == 2
    assert drive.recycled == ["promo-file", "promo", "copy-file", "copy"]
    assert report["not_empty"] == 4


@pytest.mark.parametrize("change", ["none", "mixed", "unverified", "relocated"])
def test_initial_unstable_page_rechecks_release_before_writing(drive, organizer, monkeypatch, change):
    from app.clients.guangya import DirectorySnapshotChangedError

    drive.release("release")
    if change != "unverified":
        record_episode(drive, "release", 1)
    listing = drive.list_dir
    reads = 0

    def read(key):
        nonlocal reads
        if key == "release":
            reads += 1
            if reads == 1:
                raise DirectorySnapshotChangedError("首次分页不完整")
            if reads == 2:
                if change == "relocated":
                    drive.live[key].parent_id = "other"
                elif change == "mixed":
                    drive.add("keep", key, "poster.jpg", 200)
        return listing(key)

    monkeypatch.setattr(drive, "list_dir", read)
    monkeypatch.setattr("app.modules.organize.time.sleep", lambda _: None)
    report = clean(organizer, ["release"])
    assert report["cleaned"] == int(change == "none")
    assert report.get("promo_files_recycled", 0) == (3 if change == "none" else 0)
    assert len(drive.recycled) == len(set(drive.recycled)) == (4 if change == "none" else 0)
    if change == "unverified":
        assert "缺少正片" in "".join(report["reasons"])


@pytest.mark.parametrize("clean_empty,stale", [(True, False), (True, True), (False, False)],
                         ids=["last-confirmation", "stale-list", "duplicate-cleanup-disabled"])
def test_confirmed_release_with_permanent_source_and_release_scoped_history(drive, organizer, monkeypatch, clean_empty, stale):
    monkeypatch.setenv("GY_ORGANIZE_SOURCE_DIRS", '[{"id":"source","name":"永久整理源"}]')
    drive.release("release")
    promo_ids = {item.file_id for item in drive.list_dir("release")}
    payload = {"source_dir_id": "source", "source_parent_id": "release"}
    rules = OrganizeRules(target_dir_id="archive", clean_empty=True)

    drive.add("episode-8", "release", "示例剧.S01E08.mkv", 800_000_000)
    record_episode(drive, "release", 7, source="release", operation_token="recognition-confirm:e07")
    first = {"moved": 1}
    _cleanup_confirmed_source(payload, organizer, rules, first)
    assert {item.file_id for item in drive.list_dir("release")} == promo_ids | {"episode-8"}
    assert first["source_dir_cleanup_not_empty"] == 1
    assert drive.recycled == []

    old_video = replace(drive.live["episode-8"])
    record_episode(drive, "release", 8, source="release", operation_token="recognition-confirm:e08")
    if clean_empty:
        stats = {"moved": 1, "strm_changes": [{"action": "upsert", "file_id": old_video.file_id, "parent_id": "archive"}]}
        if stale:
            listing = drive.list_dir
            previous = [old_video]

            def read_after_move(parent_id):
                if parent_id == "release" and previous:
                    return [*listing(parent_id), previous.pop()]
                return listing(parent_id)

            monkeypatch.setattr(drive, "list_dir", read_after_move)
    else:
        # 同一盘面已有两集成功记录，另一次同版回收只授权清理其原空父链。
        stats = {"moved": 0, "duplicate_recycled": 1, "duplicate_cleanup_parent_ids": ["release"]}
    _cleanup_confirmed_source(payload, organizer, replace(rules, clean_empty=clean_empty), stats)

    assert {item.file_id for item in drive.list_dir("archive")} == {"episode-7", "episode-8"}
    assert "source" in drive.live
    if clean_empty:
        assert stats["promo_files_recycled"] == 3
        assert stats["empty_dirs_cleaned"] == 1
        assert sorted(drive.recycled[:-1]) == sorted(promo_ids)
        assert drive.recycled[-1] == "release"
    else:
        assert stats["source_dir_cleanup_not_empty"] == 1
        assert {item.file_id for item in drive.list_dir("release")} == promo_ids
        assert drive.recycled == []


@pytest.mark.parametrize(
    "relocate_ancestor,stale_parent", [(False, False), (True, False), (False, True)],
    ids=["original-source", "other-source", "stale-parent-list"],
)
def test_confirmed_duplicate_cleanup_stays_in_original_source(drive, monkeypatch, relocate_ancestor, stale_parent):
    from app.modules import organize_confirmations
    from app.repositories import organize_confirmations as confirmations_repo

    deny_network = Mock(side_effect=AssertionError("禁止外联"))
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setenv("GY_ORGANIZE_SOURCE_DIRS", '[{"id":"source","name":"来源 A"},{"id":"other","name":"来源 B"}]')
    drive.add("wrapper", "source", "外层目录", is_dir=True)
    drive.add("leaf", "wrapper", "Example Movie", is_dir=True)
    name = "Example.Movie.2025.mkv"
    drive.add("kept", "other", name, 700_000_000)
    drive.add("duplicate", "leaf", name, 700_000_000)
    drive.live["duplicate"].etag = drive.live["kept"].etag

    delegate = TMDBScraper()
    match = MatchResult(tmdb_id="1122", external_id="1122", provider="tmdb", title="Example Movie",
                        year="2025", media_type="movie", confidence=1, status="matched", matched_by="manual")
    detail = {"id": 1122, "title": match.title, "release_date": "2025-01-01"}
    monkeypatch.setattr(delegate, "get_detail_with_credits", lambda *_: detail)
    monkeypatch.setattr(delegate, "match_from_tmdb", lambda *_: replace(match))
    monkeypatch.setattr(delegate, "confirm", Mock())
    rules = OrganizeRules(target_dir_id="archive", clean_empty=False, recycle_duplicates_enabled=True,
                          conflict_strategy=1, notify_enabled=False, link_strm=False)
    monkeypatch.setattr(OrganizeRules, "from_config", lambda: rules)
    monkeypatch.setattr(organize_confirmations, "GuangYaClient", lambda: drive)
    monkeypatch.setattr(organize_confirmations, "TMDBScraper", lambda: delegate)
    organizer = Organizer(client=cast(GuangYaClient, drive), scraper=FixedMatchScraper(delegate, match, detail))
    try:
        _, initial = organizer.organize("other", rules, dry_run=False, post_actions=False)
    finally:
        organizer.close()
    assert initial["moved"] == 1
    original_moves = list(drive.moves)
    kept = replace(drive.live["kept"])

    # 上级移动不会改变待清理目录的直属父级或版本。
    add_audit = db.add_organize_delete_audit
    leaf_audits = []
    if stale_parent:
        listing = drive.list_dir
        previous = [drive.file_info("leaf")]

        def read_with_delayed_child_removal(directory_id):
            if directory_id == "wrapper" and "leaf" in drive.recycled and previous:
                return [previous.pop()]
            return listing(directory_id)

        monkeypatch.setattr(drive, "list_dir", read_with_delayed_child_removal)

    def audit_then_relocate(**fields):
        audit_id = add_audit(**fields)
        if fields["file_id"] == "leaf":
            leaf_audits.append(audit_id)
            if relocate_ancestor:
                drive.live["wrapper"].parent_id = "other"
        return audit_id

    monkeypatch.setattr(db, "add_organize_delete_audit", audit_then_relocate)
    source = drive.live["duplicate"]
    candidate = {"tmdb_id": "1122", "title": match.title, "year": match.year, "media_type": "movie", "score": 0.9}
    selection, *_ = organize_confirmations.create_confirmation_actions(
        {"source_dir_id": "source", "source_parent_id": "leaf", "directory": "Example Movie",
         "files": [{"file_id": source.file_id, "name": source.name, "parent_id": source.parent_id,
                    "etag": source.etag, "size": source.size}],
         "candidates": [candidate]},
        rules, chat_id="42", notification_suppressed=True,
    )
    token = selection.callback_data.split(":")[1]
    organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
    claimed = confirmations_repo.claim_queued_organize_confirmation(token)
    assert claimed is not None
    payload, candidate, selected_index = organize_confirmations._selected_candidate(claimed)
    result = organize_confirmations._execute_guangya_confirmation(
        token, payload, candidate, selected_index=selected_index, chat_id="42",
    )
    assert result["stats"]["duplicate_recycled"] == 1, {
        key: result["stats"].get(key) for key in ("moved", "failed", "skipped", "skip_reasons", "media_items")
    }

    db.init_db()
    replay = organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
    assert replay["replayed"]
    assert len(leaf_audits) == 1
    assert drive.moves == original_moves and drive.live["kept"] == kept
    assert drive.recycled == (["duplicate"] if relocate_ancestor else ["duplicate", "leaf", "wrapper"])
    row = confirmations_repo.get_organize_confirmation(token)
    assert row is not None and row["status"] == "completed"
    stats = json.loads(row["result_json"])
    assert stats["duplicate_recycled"] == 1
    assert stats["empty_dirs_cleaned"] == (0 if relocate_ancestor else 2)
    assert stats.get("source_dir_cleanup_failed", 0) == int(relocate_ancestor)
    audits = {entry["file_id"]: entry["status"] for entry in db.list_organize_delete_audits()}
    assert audits["duplicate"] == "success"
    assert audits["leaf"] == ("blocked" if relocate_ancestor else "success")
    assert {"source", "other", "archive"} <= drive.live.keys()
    deny_network.assert_not_called()


@pytest.mark.parametrize("unknown", ["采访花絮.MKV", "www.Butailing.com.S01E01.MKV", f"{PROMO_STEM}.zip", "字幕.srt"])
def test_unknown_file_preserves_every_member_of_an_archived_release(drive, organizer, unknown):
    drive.release("mixed")
    record_episode(drive, "mixed", 1)
    drive.add("unknown", "mixed", unknown, PROMO_FILES["MKV"])
    before = set(drive.live)
    clean(organizer, ["mixed"])
    assert set(drive.live) == before
    assert drive.recycled == []


@pytest.mark.parametrize("change", [{"name": "剧组采访.MKV"}, {"etag": "new-content-etag"}], ids=["renamed", "etag-changed"])
def test_promo_file_changed_before_recycle_is_preserved_and_audited_as_blocked(drive, organizer, monkeypatch, change):
    drive.add("release", "source", "发布目录", is_dir=True)
    drive.add("clip", "release", f"{PROMO_STEM}.MKV", PROMO_FILES["MKV"])
    record_episode(drive, "release", 8)
    changed = replace(drive.live["clip"], **change)
    file_info = drive.file_info

    def read_current_file(file_id):
        if file_id == "clip":
            drive.live[file_id] = changed
        return file_info(file_id)

    monkeypatch.setattr(drive, "file_info", read_current_file)
    report = clean(organizer, ["release"])

    assert report["cleaned"] == 0
    assert drive.list_dir("release") == [changed]
    assert drive.recycled == []
    audits = db.list_organize_delete_audits()
    assert [(row["file_id"], row["status"]) for row in audits] == [("clip", "blocked")]


def test_archive_evidence_must_match_both_parent_and_current_source_tree(drive, organizer):
    for directory in ("unarchived", "failed", "wrong-source", "moved", "sibling"):
        drive.release(directory)
    record_episode(drive, "sibling", 1)
    record_episode(drive, "failed", 2, status="failed")
    record_episode(drive, "wrong-source", 3, source="other")
    drive.add("wrapper", "source", "外层目录", is_dir=True)
    drive.live["moved"].parent_id = "wrapper"
    record_episode(drive, "moved", 4)
    # 已扫描的目录通过上级移出了原来源；其自身的 ID、名字及直接父级仍稳定。
    drive.live["wrapper"].parent_id = "other"
    before = set(drive.live)
    clean(organizer, ["unarchived", "failed", "wrong-source", "moved"])
    assert set(drive.live) == before
    assert drive.recycled == []


@pytest.mark.parametrize("interrupt", ["cancel", "provider_failure"])
def test_partial_recycle_resumes_from_live_members_without_replaying_success(drive, organizer, monkeypatch, interrupt):
    drive.release("partial")
    record_episode(drive, "partial", 1)
    members = {item.file_id for item in drive.list_dir("partial")}
    with monkeypatch.context() as scoped:
        if interrupt == "provider_failure":
            delete_files = drive.delete

            def fail_after_first(file_ids):
                for file_id in file_ids:
                    if drive.recycled:
                        raise RuntimeError("模拟云盘拒绝本次回收")
                    delete_files([file_id])
                return True

            scoped.setattr(drive, "delete", fail_after_first)
        report = clean(
            organizer, ["partial"],
            cancel_check=(lambda: bool(drive.recycled)) if interrupt == "cancel" else None,
        )

    assert report["stopped" if interrupt == "cancel" else "delete_failures"]
    assert report["promo_files_recycled"] == 1
    assert len(drive.recycled) == 1
    assert drive.recycled[0] in members
    assert {item.file_id for item in drive.list_dir("partial")} == members - set(drive.recycled)
    report = clean(organizer, ["partial"])
    assert report["cleaned"] == 1 and report["delete_failures"] == 0
    assert report["promo_files_recycled"] == 2
    assert sorted(drive.recycled) == sorted(members | {"partial"})
    assert set(drive.live) == {"source", "archive", "other", "episode-1"}


@pytest.mark.parametrize("observation", ["stale", "returned", "moved_elsewhere", "read_failed"])
def test_organize_rechecks_stale_video_mixed_with_release_promos(drive, monkeypatch, observation):
    deny_network = Mock(side_effect=AssertionError("禁止外联"))
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    drive.release("release")
    drive.add("video", "release", "Example.Movie.2025.1080p.mkv", 700_000_000)
    original = replace(drive.live["video"])
    list_dir, file_info = drive.list_dir, drive.file_info
    reads_after_move = 0

    def listing(parent_id):
        nonlocal reads_after_move
        if parent_id == "release" and drive.moves:
            reads_after_move += 1
            if reads_after_move == 1:
                if observation == "returned":
                    drive.live["video"] = replace(original)
                elif observation == "moved_elsewhere":
                    drive.live["video"].parent_id = "other"
            if reads_after_move <= 2 and observation != "returned":
                return [*list_dir(parent_id), original]
        return list_dir(parent_id)

    def detail(file_id):
        if observation == "read_failed" and file_id == "video" and reads_after_move:
            raise TimeoutError("测试文件详情读取失败")
        return file_info(file_id)

    monkeypatch.setattr(drive, "list_dir", listing)
    monkeypatch.setattr(drive, "file_info", detail)
    delegate = TMDBScraper()
    match = MatchResult(tmdb_id="1122", external_id="1122", provider="tmdb", title="Example Movie",
                        year="2025", media_type="movie", confidence=1, status="matched", matched_by="manual")
    scraper = FixedMatchScraper(delegate, match, {"id": 1122, "title": match.title, "release_date": "2025-01-01"})
    organizer = Organizer(client=cast(GuangYaClient, drive), scraper=scraper)
    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, link_strm=False,
                          notify_enabled=False, media_probe_enabled=False, media_info_enabled=False)
    try:
        _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
    finally:
        organizer.close()
        delegate.close()

    deny_network.assert_not_called()
    assert (stats["moved"], stats["failed"]) == (1, 0)
    (file_id, target_id), = drive.moves
    log, = db.list_organize_logs(limit=10)
    assert (log["status"], log["file_id"], log["current_parent_id"]) == ("success", file_id, target_id)
    audits = db.list_organize_delete_audits()
    if observation == "stale":
        assert drive.live[file_id].parent_id == target_id
        assert (stats["promo_files_recycled"], stats["empty_dirs_cleaned"]) == (3, 1)
        expected = sorted(["release", *(f"release-{ext}" for ext in PROMO_FILES)])
        assert sorted(drive.recycled) == expected
        assert sorted((row["file_id"], row["status"]) for row in audits) == [(item, "success") for item in expected]
    else:
        assert not drive.recycled and not audits
        assert stats["empty_dirs_cleaned"] == 0 and "release" in drive.live
        assert stats.get("empty_dir_cleanup_failed", 0) == int(observation == "read_failed")
        assert stats.get("empty_dir_cleanup_not_empty", 0) == int(observation != "read_failed")


@pytest.mark.parametrize("writer", [False, True], ids=["serial", "shared-writer"])
def test_batch_rechecks_stale_promos_after_later_groups_without_replaying_writes(drive, organizer, monkeypatch, writer):
    from threading import Lock
    from tests.test_guangya_read_contracts import ReadClient

    gate = Lock() if writer else None
    for n, key in enumerate(("a", "b", "c"), 1):
        drive.release(key)
        record_episode(drive, key, n)
    original = drive.list_dir
    before = original("a")
    pending = set()
    reread = set()

    def listing(key):
        if key in ("a", "b") and key in drive.live and not original(key):
            if key not in pending:
                pending.add(key)
                if key == "a":
                    return before
                return ReadClient({"msg": "success", "data": {"total": 1}}).list_dir(key)
            assert "c" in drive.recycled  # 先完成后续组，再复核本批疑似旧读
            assert gate is None or gate.locked()
            reread.add(key)
        return original(key)

    monkeypatch.setattr(drive, "list_dir", listing)
    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, notify_enabled=False, link_strm=False)
    _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False, execution_lock=gate)
    assert reread == {"a", "b"}
    assert stats["empty_dirs_cleaned"] == stats["empty_dir_cleanup_candidates"] == 3
    assert stats["promo_files_recycled"] == 9
    assert not stats.get("empty_dir_cleanup_failed") and not stats.get("empty_dir_cleanup_not_empty")
    assert not stats.get("empty_dir_cleanup_reasons")
    assert len(drive.recycled) == len(set(drive.recycled)) == 12
    assert all(g["status"] == "completed" and g["cleanup"]["empty_dirs_cleaned"] == 1
               for g in stats["group_results"])
    assert all(g["status"] == "completed" for g in stats["source_groups"])


@pytest.mark.parametrize("new_member", ["", "other.mp4", f"{PROMO_STEM}.MP4"], ids=["stable", "unknown", "new-promo"])
def test_batch_rechecks_parent_promos_after_confirming_child_is_empty(drive, monkeypatch, new_member):
    from threading import Lock

    from tests.test_organize_specials import _ExactTVClient

    drive.add("parent", "source", "Example Show", is_dir=True)
    drive.add("child", "parent", "Disc 02", is_dir=True)
    drive.add("outer", "parent", "Example.Show.S01E01.1080p.mkv", 8_000_000)
    drive.add("inner", "child", "Example.Show.S01E02.1080p.mkv", 8_000_000)
    drive.add("promo", "parent", f"{PROMO_STEM}.DOC", 128)
    old_child_entry = replace(drive.live["inner"])
    original_list = drive.list_dir
    seen_stale = created = False

    def list_dir(parent):
        nonlocal seen_stale, created
        entries = original_list(parent)
        if parent == "child" and not entries and parent in drive.live and not seen_stale:
            seen_stale = True
            return [old_child_entry]
        if new_member and parent == "parent" and "child" in drive.recycled and not created:
            created = True
            drive.add("new", "parent", new_member, 128)
            return original_list(parent)
        return entries

    monkeypatch.setattr(drive, "list_dir", list_dir)
    scraper = TMDBScraper(client=cast(TMDBClient, _ExactTVClient()))
    organizer = Organizer(client=cast(GuangYaClient, drive), scraper=scraper)
    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, notify_enabled=False,
                          link_strm=False, small_file_mb=1, region_split=False, year_split=False,
                          media_probe_enabled=False, media_info_enabled=False)
    try:
        _, stats = organizer.organize("source", rules, dry_run=False, automatic=True,
                                      post_actions=False, execution_lock=Lock())
    finally:
        organizer.close()
        scraper.close()

    assert seen_stale and stats["moved"] == 2 and not stats["failed"]
    if new_member:
        assert created and {"new", "promo", "parent"} <= drive.live.keys()
        assert drive.recycled == ["child"]
    else:
        assert drive.recycled == ["child", "promo", "parent"]
        assert stats["promo_files_recycled"] == 1 and stats["empty_dirs_cleaned"] == 2


@pytest.mark.parametrize("same_episode", [True, False], ids=["competing-versions", "different-episodes"])
def test_organize_associates_sidecars_by_parent_when_subdirectory_names_match(drive, same_episode):
    from app.modules.directory_scrape import DirectoryScrapeService
    from unittest.mock import patch
    from tests.test_organize_specials import _ExactTVClient

    drive.add("parent", "source", "Example Show", is_dir=True)
    for directory, number, size in [("first", 1, 8_000_000), ("second", 1 if same_episode else 2, 4_000_000)]:
        drive.add(directory, "parent", "Disc 01", is_dir=True)
        stem = f"Example.Show.S01E{number:02d}.1080p"
        drive.add(f"{directory}-video", directory, f"{stem}.mkv", size)
        drive.add(f"{directory}-nfo", directory, f"{stem}.nfo", 80)
        drive.add(f"{directory}-sub", directory, f"{stem}.zh.srt", 80)
    scraper = TMDBScraper(client=cast(TMDBClient, _ExactTVClient()))
    organizer = Organizer(client=cast(GuangYaClient, drive), scraper=scraper)
    rules = OrganizeRules(target_dir_id="archive", conflict_strategy=2, clean_empty=True,
                          notify_enabled=False, link_strm=False, small_file_mb=1,
                          region_split=False, year_split=False, media_info_enabled=False)
    try:
        service = DirectoryScrapeService(client=cast(GuangYaClient, drive), scraper=scraper, rules_loader=lambda: rules)
        try:
            inspection = service.inspect("admin", "parent")
            with patch.object(scraper, "get_detail_with_credits", side_effect=scraper.client.detail):
                preview = service.preview("admin", inspection["inspection_id"], "4242", "tv")
            assert not preview["cloud_write"] and not drive.moves and not drive.recycled
            assert {(item["file_id"], item["video_file_id"]) for item in preview["companion_plans"]} == {
                (f"{parent}-{kind}", f"{parent}-video") for parent in ("first", "second") for kind in ("nfo", "sub")
            }
        finally:
            service.close()
        plans, stats = organizer.organize("source", rules, dry_run=False, automatic=True, post_actions=False)
    finally:
        organizer.close()
        scraper.close()

    assert {(plan.file_id, plan.original_parent_id) for plan in plans} == {
        ("first-video", "first"), ("second-video", "second"),
    }
    assert stats["metadata_moved"] == (2 if same_episode else 4)
    assert {"first-nfo", "first-sub"} <= drive.live.keys()
    assert drive.live["first-nfo"].parent_id == drive.live["first-video"].parent_id
    if same_episode:
        assert {"second-video", "second-nfo", "second-sub"} <= set(drive.recycled)
    else:
        assert drive.live["second-nfo"].parent_id == drive.live["second-video"].parent_id
    for row in db.list_organize_logs():
        assert {item["original_parent_id"] for item in db.list_organize_log_items(row["id"])} == {row["original_parent_id"]}


@pytest.mark.parametrize("next_state", ["empty", "new", "renamed", "moved", "stale", "cancel"])
def test_recheck_only_accepts_same_empty_directory(drive, organizer, monkeypatch, next_state):
    drive.release("group")
    record_episode(drive, "group", 1)
    original = drive.list_dir
    snapshot = original("group")
    probes = 0

    def listing(key):
        nonlocal probes
        if key == "group" and not original(key):
            probes += 1
            if probes == 1:
                if next_state == "new":
                    drive.add("new", key, "new.txt", 3)
                elif next_state == "renamed":
                    drive.live[key].name = "new"
                elif next_state == "moved":
                    drive.live[key].parent_id = "other"
                return snapshot[-1:]
            if next_state == "stale":
                return snapshot
        return original(key)

    monkeypatch.setattr(drive, "list_dir", listing)
    result = clean(organizer, ["group"], cancel_check=lambda: next_state == "cancel" and probes > 0)
    assert result["promo_files_recycled"] == 3
    assert result["cleaned"] == int(next_state == "empty")
    assert ("group" in drive.live) == (next_state != "empty")
    assert result["delete_failures"] == int(next_state == "stale")
    assert result["not_empty"] == int(next_state == "new")
    assert result["unavailable"] == int(next_state in ("renamed", "moved"))
    assert bool(result.get("stopped")) == (next_state == "cancel")
    if next_state == "new":
        assert "new" in drive.live
    assert probes <= 4
    assert len(drive.recycled) == len(set(drive.recycled)) == 3 + result["cleaned"]


@pytest.mark.parametrize("fail_during_read", [True, False], ids=["guarded-read", "write-uncertain"])
def test_only_prewrite_pagination_failure_can_reopen_directory_cleanup(
    drive, organizer, monkeypatch, tmp_path, fail_during_read,
):
    from unittest.mock import Mock
    from app.clients.guangya import DirectorySnapshotChangedError

    drive.add("dir", "source", "dir", is_dir=True)
    client = GuangYaClient(token_file=tmp_path / "unused.json")
    provider = Mock(spec=["fs_delete", "fs_files"])
    provider.fs_delete.return_value = {"code": 0}
    empty = {"msg": "success", "data": {}}
    if fail_during_read:
        provider.fs_files.side_effect = [empty, {"msg": "success", "data": {"total": 1}}, empty, empty]
    else:
        provider.fs_files.return_value = empty
        provider.fs_delete.side_effect = DirectorySnapshotChangedError("写入后结果未知")
    monkeypatch.setattr(client, "_raw", provider)
    monkeypatch.setattr(client, "_ensure_fresh_token", lambda: None)
    monkeypatch.setattr(client, "_invalidate_if_stale", lambda: False)
    monkeypatch.setattr(client, "file_info", drive.file_info)
    monkeypatch.setattr(drive, "delete_empty_directory", client.delete_empty_directory)

    report = clean(organizer, ["dir"])
    assert report["cleaned"] == int(fail_during_read)
    assert report["delete_failures"] == int(not fail_during_read)
    provider.fs_delete.assert_called_once_with(["dir"])
    assert {row["status"] for row in db.list_organize_delete_audits()} == (
        {"blocked", "success"} if fail_during_read else {"interrupted"}
    )


def test_unsettled_pages_report_one_partial_group_and_manual_empty_cleanup_can_finish(drive, organizer, monkeypatch):
    from tests.test_guangya_read_contracts import ReadClient

    drive.release("stale")
    record_episode(drive, "stale", 1)
    original = drive.list_dir
    attempts = 0

    def listing(key):
        nonlocal attempts
        if key == "stale" and not original(key):
            attempts += 1
            return ReadClient({"msg": "success", "data": {"total": 1}}).list_dir(key)
        return original(key)

    rules = OrganizeRules(target_dir_id="archive", clean_empty=True, link_strm=False)
    with monkeypatch.context() as patch:
        patch.setattr(drive, "list_dir", listing)
        _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
    assert 1 < attempts <= 3
    assert stats["empty_dir_cleanup_failed"] == stats["empty_dir_cleanup_candidates"] == 1
    assert stats["failed"] == stats["empty_dirs_cleaned"] == 0
    assert stats["promo_files_recycled"] == len(drive.recycled) == 3
    group, = stats["group_results"]
    assert group["status"] == stats["source_groups"][0]["status"] == "partial"
    assert group["cleanup"]["empty_dir_cleanup_failed"] == 1
    assert "分页" in "".join(group["cleanup"]["reasons"])
    assert organizer.clean_empty_dirs("source") == 1
    assert organizer.clean_empty_dirs("source") == 0
    assert len(drive.recycled) == len(set(drive.recycled)) == 4
    assert set(drive.live) == {"source", "archive", "other", "episode-1"}
