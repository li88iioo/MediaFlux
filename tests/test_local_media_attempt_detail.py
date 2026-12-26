"""Exercise the actual local file transaction and task detail after replacing a rolled-back plan."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.responses import JSONResponse

from app.modules.local_move_transaction import LocalMoveTransaction
from app.modules.scraper import MatchResult
from app.repositories import local_media as media
from app.routes import local_media_api
from tests.test_qb_local_media_pipeline import pipeline as pipeline
from tests.test_qb_local_media_pipeline import source


@pytest.mark.parametrize("prior_attempt", [False, True])
def test_detail_preserves_rolled_back_and_current_execution_attempts(tmp_path, pipeline, monkeypatch, prior_attempt):
    _, scheduler, _, _ = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source_id = source(incoming, library, enabled=False)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    video.write_bytes(b"video")
    subtitle.write_bytes(b"subtitle")
    service = scheduler.service
    monkeypatch.setattr(local_media_api, "require_api_login", Mock())
    monkeypatch.setattr(local_media_api, "get_local_media_service", lambda: service)
    monkeypatch.setattr(local_media_api, "notify_local_media_task", Mock())
    monkeypatch.setattr(service.scraper, "match_from_tmdb", lambda tmdb_id, _kind: MatchResult(
        tmdb_id, {"11": "First Movie", "44": "Second Movie"}[tmdb_id], "2026", "movie", confidence=1.0,
    ))
    req = Mock()

    def inspect():
        result = local_media_api.inspect_path(req, {"source_id": source_id, "path": str(release)})
        assert isinstance(result, dict)
        return result["inspection_id"]

    def preview(inspection_id, tmdb_id):
        result = local_media_api.preview_media(req, {
            "inspection_id": inspection_id, "tmdb_id": tmdb_id, "media_type": "movie",
        })
        assert isinstance(result, dict)
        assert result["status"] == "planned" and len(result["plans"]) == 2
        return result["preview_digest"]

    def execute(inspection_id, digest):
        return local_media_api.execute_media(req, {"inspection_id": inspection_id, "preview_digest": digest})

    inspection_id = inspect()
    old_digest = preview(inspection_id, "11")
    old_task_id = None
    if prior_attempt:
        publish = LocalMoveTransaction._publish_no_replace

        def fail_subtitle(_cls, original, target):
            if Path(target).suffix == ".ass":
                raise OSError("fixture: second file could not be written")
            return publish(original, target)

        with monkeypatch.context() as fault:
            fault.setattr(LocalMoveTransaction, "_publish_no_replace", classmethod(fail_subtitle))
            rejected = execute(inspection_id, old_digest)
            assert isinstance(rejected, JSONResponse) and rejected.status_code >= 400
        old, = media.list_local_media_tasks()
        old_task_id = old.id
        assert old.status == "failed" and video.read_bytes() == b"video" and subtitle.read_bytes() == b"subtitle"
        assert not list(library.rglob("*.mkv"))
        inspection_id = inspect()
    new_digest = preview(inspection_id, "44")
    assert old_digest != new_digest
    rejected = execute(inspection_id, old_digest)
    assert isinstance(rejected, JSONResponse) and rejected.status_code == 400
    assert video.exists() and subtitle.exists()
    result = execute(inspection_id, new_digest)
    assert isinstance(result, dict)
    assert result["status"] == "completed"
    assert isinstance(result["task_id"], int)
    detail = local_media_api.task_detail(result["task_id"], req)
    assert isinstance(detail, dict)
    task = detail["task"]
    assert isinstance(task, dict) and task["title"] == "Second Movie"
    assert all("Second Movie" in row["target_path"] for row in detail["items"])
    assert sorted(Path(path).read_bytes() for path in result["moved"]) == [b"subtitle", b"video"]
    assert not list(library.rglob("First Movie*"))
    steps = detail["steps"]
    assert all("operation_token" not in row for row in steps)
    if prior_attempt:
        assert result["task_id"] == old_task_id
        assert [row["step_index"] for row in steps] == [1, 2, 1, 2]
        assert [row["status"] for row in steps] == ["rolled_back", "failed", "completed", "completed"]
        assert [("First Movie" in row["target_path"]) for row in steps] == [True, True, False, False]
        assert [row["attempt"] for row in steps] == [1, 1, 2, 2]
        assert [row["current_attempt"] for row in steps] == [False, False, True, True]
        assert [row["id"] for row in steps] == sorted(row["id"] for row in steps)
    else:
        assert [row["step_index"] for row in steps] == [1, 2]
        assert [row["status"] for row in steps] == ["completed", "completed"]
        assert [(row["attempt"], row["current_attempt"]) for row in steps] == [(1, True), (1, True)]
