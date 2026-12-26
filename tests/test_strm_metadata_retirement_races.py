"""本地编辑、候补接管和元数据退役共用真实磁盘、队列与索引。"""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import cast

import pytest

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import strm, strm_metadata_worker
from app.repositories import strm as repo
from tests.support import isolated_test_database
from tests.test_strm_metadata_queue import _TreeClient, _Response


SOURCE = "source"
INDEX = "guangya-meta:source"
PRIOR = b"original local subtitle"
UPDATE = b"updated cloud subtitle"
EDIT = b"new text saved by the local editor"


class Cloud(_TreeClient):
    def file_info(self, file_id):
        return next((item for files in self.tree.values() for item in files if item.file_id == file_id), None)


class Download(_Response):
    def __init__(self, content):
        self.content = content
        self.headers = {"Content-Length": str(len(content))}

    def iter_content(self, chunk_size):
        yield self.content


class MetadataLibrary:
    def __init__(self, root, monkeypatch):
        self.root = root
        self.output = root / strm.STRM_SUBDIR
        self.cloud = Cloud({SOURCE: []})
        self.contents = {}
        self.errors = set()
        monkeypatch.setattr(strm.requests, "get", self.download)
        self.options = dict(
            source_dir_id=SOURCE, base_url="https://play.invalid", strm_root=str(root),
            client=cast(GuangYaClient, self.cloud), video_exts={"mkv"}, metadata_exts={"srt", "jpg"},
            refresh_policy=repo.StrmRefreshPolicy(media_root=str(self.output), enabled=False),
        )

    def download(self, url, **_kwargs):
        file_id = url.rsplit("/", 1)[-1]
        if file_id in self.errors:
            raise TimeoutError("fixture CDN unavailable")
        return Download(self.contents[file_id])

    def fresh_worker(self):
        worker = strm_metadata_worker.STRMMetadataWorker()
        worker._client = cast(GuangYaClient, self.cloud)
        return worker

    def file(self, file_id, name, data, etag="v1"):
        self.contents[file_id] = data
        return GuangYaFile(file_id, name, False, len(data), etag, SOURCE)

    def full(self):
        return strm.sync_strm(**self.options, clean_invalid=True, clean_empty_dirs=False)

    def change(self, file, action="upsert"):
        result = strm.sync_strm_incremental(
            **self.options,
            changes=[{**vars(file), "kind": "metadata", "source_id": SOURCE, "action": action, "rel_dir": ""}],
        )
        assert not result["fallback_required"], result
        return result


@pytest.fixture
def library(tmp_path, monkeypatch):
    with isolated_test_database():
        monkeypatch.setenv("STRM_ROOT", str(tmp_path))
        monkeypatch.setenv("STRM_METADATA_ENABLED", "1")
        monkeypatch.setenv("STRM_METADATA_EXTS", "srt,jpg")
        yield MetadataLibrary(tmp_path, monkeypatch)


@pytest.mark.parametrize("phase", ["create", "detach", "replace", "rollback"])
def test_local_save_wins_at_metadata_filesystem_boundary(library, monkeypatch, phase):
    name = "Film.zh.srt"
    target = library.output / name
    if phase != "create":
        prior = library.file("caption", name, PRIOR)
        library.cloud.tree[SOURCE] = [prior]
        assert library.full()["metadata_queued"] == 1
        assert library.fresh_worker()._process_one()
        assert target.read_bytes() == PRIOR
    current = library.file("caption", name, UPDATE, etag="v2")
    library.cloud.tree[SOURCE] = [current]
    assert library.change(current)["metadata_queued"] == 1
    if phase == "rollback":
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_caption BEFORE UPDATE ON strm_index WHEN NEW.etag='v2' "
                "BEGIN SELECT RAISE(ABORT,'fixture index insert failure'); END"
            )

    reached, written = Event(), Event()
    actual_replace = os.replace
    def boundary(source, destination):
        src, dst = Path(source), Path(destination)
        if reached.is_set():
            return
        relevant = (
            (dst == target and src.suffix == ".backup") if phase == "rollback"
            else (src == target and dst.suffix == ".backup" or dst == target and src.suffix == ".part")
            if phase == "detach" else (dst == target and src.suffix == ".part")
        )
        if relevant:
            reached.set()
            assert written.wait(5), "the editor did not complete the real local save"

    def replace_file(source, destination, *args, **kwargs):
        boundary(source, destination)
        return actual_replace(source, destination, *args, **kwargs)

    original_publish = strm.move_entry_no_replace_at

    def publish(source, destination, **kwargs):
        boundary(source, destination)
        return original_publish(source, destination, **kwargs)

    def edit():
        assert reached.wait(5), "metadata install never reached the filesystem boundary"
        try:
            if phase == "detach":
                target.write_bytes(EDIT)
            else:
                editor = target.with_suffix(".editor")
                editor.write_bytes(EDIT)
                actual_replace(editor, target)
        finally:
            written.set()

    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(strm, "move_entry_no_replace_at", publish)
    with ThreadPoolExecutor(max_workers=1) as editor:
        change = editor.submit(edit)
        assert library.fresh_worker()._process_one()
        change.result(timeout=7)

    assert target.read_bytes() == EDIT
    rows = repo.list_strm_index(INDEX)
    assert [row["etag"] for row in rows] == ([] if phase == "create" else ["v1"])
    [job] = repo.list_strm_metadata_queue()
    assert (job["status"], job["attempts"]) == ("retry_wait", 1)


@pytest.mark.parametrize("first", ["original", "reserve"])
def test_renamed_subtitle_keeps_old_copy_until_replacement_settles(library, first):
    clip = GuangYaFile("video", "Silver Pines.mkv", False, 100, "v1", SOURCE)
    original = library.file("original", "Silver Pines.zh.srt", PRIOR)
    backup = library.file("reserve", "Silver  Pines.zh.srt", b"reserve subtitle")
    library.cloud.tree[SOURCE] = [clip, backup if first == "reserve" else original]
    assert library.full()["metadata_queued"] == 1
    assert library.fresh_worker()._process_one()
    if first == "reserve":
        library.cloud.tree[SOURCE] = [clip, original, backup]
        assert library.full()["metadata_queued"] == 1
        assert library.fresh_worker()._process_one()
    renamed = replace(original, name="New Title.zh.srt")
    library.cloud.tree[SOURCE] = [clip, renamed, backup]
    library.errors.add("reserve")
    assert library.change(renamed)["metadata_queued"] == 2
    worker = library.fresh_worker()
    assert worker._process_one() and worker._process_one()
    old = library.output / original.name
    assert old.read_bytes() == PRIOR
    assert (library.output / renamed.name).read_bytes() == PRIOR
    assert (library.output / "Silver Pines.strm").is_file()
    assert library.full()["metadata_cleaned"] == 0
    assert old.read_bytes() == PRIOR
    pending = repo.list_strm_path_cleanup(INDEX)
    assert {row["strm_path"] for row in pending} == {str(old)}
    assert any(row["file_id"] == "original" and row["content_fingerprint"] == strm._content_fingerprint(old)
               for row in pending)
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE strm_metadata_queue SET next_attempt_at=? WHERE file_id='reserve' AND status='retry_wait'",
            (db.now(),),
        )
    library.errors.clear()
    assert library.fresh_worker()._process_one()
    assert old.read_bytes() == b"reserve subtitle"
    assert not repo.list_strm_path_cleanup(INDEX)
    assert {(row["file_id"], row["strm_path"]) for row in repo.list_strm_index(INDEX)} == {
        ("reserve", str(old)), ("original", str(library.output / renamed.name)),
    }


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_only_verified_poster_retirement_resolves_failure(library, monkeypatch, mode):
    poster = library.file("art", "poster.jpg", PRIOR)
    library.cloud.tree[SOURCE] = [poster]
    assert library.full()["metadata_queued"] == 1
    assert library.fresh_worker()._process_one()
    updated = library.file("art", poster.name, UPDATE, etag="v2")
    library.cloud.tree[SOURCE] = [updated]
    library.errors.add("art")
    assert library.change(updated)["metadata_queued"] == 1
    assert library.fresh_worker()._process_one()
    [failure] = db.list_strm_failures(status="open", action="metadata")
    original = library.output / poster.name
    library.cloud.tree[SOURCE] = []

    def unavailable(_parent):
        raise OSError("listing unavailable")

    with monkeypatch.context() as offline:
        offline.setattr(library.cloud, "list_dir", unavailable)
        assert library.full()["clean_skipped"]
    assert original.read_bytes() == PRIOR
    assert [row["id"] for row in db.list_strm_failures(status="open", action="metadata")] == [failure["id"]]

    result = library.full() if mode == "full" else library.change(updated, "remove")
    assert result["metadata_cleaned"] == 1 and not result["clean_skipped"]
    assert not original.exists() and not repo.list_strm_index(INDEX)
    assert not db.list_strm_failures(status="open", action="metadata")
    [closed] = db.list_strm_failures(status="resolved", action="metadata")
    assert (closed["id"], closed["error"]) == (failure["id"], failure["error"])
    [job] = repo.list_strm_metadata_queue()
    assert job["status"] == "cancelled"
