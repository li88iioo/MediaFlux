"""用真实预览、SQLite 任务和文件事务验证本地原地整理。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

import pytest

from app import database as db
from app.modules.local_media_service import LocalMediaService, LocalMovePlan
from app.modules.local_move_transaction import LocalMoveError, LocalMoveTransaction
from app.modules.local_path_mapping import PathMappingError
from app.modules.local_storage import LocalFilesystemAdapter
from app.modules.organize import OrganizeRules
from app.modules.scraper import MatchResult, TMDBScraper
from app.modules.local_media_models import qb_torrent_identity
from app.repositories import local_media as repo
from tests.support import isolated_test_database
from tests.test_local_media_service import FakeScraper, QB_FIXTURE_URL, qb_fixture_files, qb_torrent_at


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    with isolated_test_database(), patch("socket.socket.connect", side_effect=AssertionError("network forbidden")):
        factory = Library(root)
        try:
            yield factory
        finally:
            factory.service.close()


class Library:
    def __init__(self, root: Path):
        self.root = root
        self.source_id = repo.create_local_media_source("原地整理", "", "", str(root), enabled=False)
        self.target("tv", root)
        self.scraper = FakeScraper(MatchResult(
            tmdb_id="42", title="Example Show", year="2026", media_type="tv", confidence=1.0,
        ))
        self.service = LocalMediaService(scraper=cast(TMDBScraper, self.scraper))
        self.rules = OrganizeRules(
            region_split=False, year_split=False, clean_empty=True, emby_refresh=False,
            small_file_mb=0, conflict_strategy=2,
        )

    def target(self, category: str, path: Path):
        repo.upsert_local_library_target(self.source_id, category, str(path))

    def configure(self, *targets: tuple[str, Path], enabled: bool = False):
        repo.save_local_media_source_bundle(
            source_id=self.source_id, name="原地整理", qb_profile="", qb_path_prefix="",
            local_root=str(self.root), enabled=enabled, media_type="auto", mode="move",
            targets=[{"category": category, "path": str(path)} for category, path in targets],
        )

    def write(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def preview(self, path: Path, *, select_match: bool = True):
        inspection = self.service.inspect_source("admin", self.source_id, path)
        with patch.object(OrganizeRules, "from_config", return_value=self.rules), patch(
            "app.modules.local_media_service.probe_local_media_profile", return_value=None,
        ):
            return self.service.preview(
                "admin", inspection["inspection_id"], "42" if select_match else "", self.scraper.result.media_type,
            )

    def confirm(self, preview: dict) -> int:
        return self.service.create_manual_task(
            "admin", preview["inspection_id"], preview_digest=preview["preview_digest"],
        )

    def execute(self, task_id: int, *, qb=None):
        with patch.object(OrganizeRules, "from_config", return_value=self.rules), patch(
            "app.modules.local_media_service.probe_local_media_profile", return_value=None,
        ):
            return self.service.execute_task("admin", task_id, qb_client=qb)


def test_group_moves_with_subtitle_and_reruns_without_touching_the_library(library):
    first = library.write("Release/Example.Show.S01E01.mkv", b"episode-one")
    second = library.write("Release/Example.Show.S01E02.mkv", b"episode-two")
    subtitle = library.write("Release/Example.Show.S01E01.zh.ass", b"subtitles")
    junk = library.write("Release/site.url", b"keep even inside the selected group")
    other = library.write("Other Show/Other.Show.S01E01.mkv", b"not selected")
    sibling_empty = other.parent / "Empty"
    sibling_empty.mkdir()

    walk = LocalFilesystemAdapter._walk_files
    scanned = []

    def record_walk(adapter, start, *, strict):
        scanned.append(start)
        return walk(adapter, start, strict=strict)

    with patch.object(LocalFilesystemAdapter, "_walk_files", new=record_walk):
        preview = library.preview(first.parent)
        outputs = {item["source_path"]: Path(item["target_path"]) for item in preview["plans"]}
        assert set(outputs) == {p.relative_to(library.root).as_posix() for p in (first, second, subtitle)}
        assert {item["action"] for item in preview["plans"]} == {"move"}
        assert preview["cleanup"] == []
        assert {path.parent.parent.parent for path in outputs.values()} == {library.root}
        task_id = library.confirm(preview)
        result = library.execute(task_id)

    assert set(scanned) == {first.parent}
    assert result["status"] == "completed"
    assert set(result["moved"]) == {str(p) for p in outputs.values()}
    assert result["deleted_junk"] == []
    assert all(not p.exists() for p in (first, second, subtitle))
    assert sibling_empty.is_dir() and library.root.is_dir()
    assert junk.read_bytes() == b"keep even inside the selected group"
    assert other.read_bytes() == b"not selected"
    assert {p.read_bytes() for p in outputs.values()} == {b"episode-one", b"episode-two", b"subtitles"}
    identities = {path: path.stat() for path in outputs.values()}

    rerun = library.preview(next(iter(outputs.values())).parent)
    assert len(rerun["plans"]) == 3
    assert {item["action"] for item in rerun["plans"]} == {"skip"}
    assert {library.root / item["source_path"] for item in rerun["plans"]} == set(outputs.values())
    assert all(library.root / item["source_path"] == Path(item["target_path"]) for item in rerun["plans"])
    rerun_id = library.confirm(rerun)
    result = library.execute(rerun_id)
    assert result["status"] == "completed" and result["moved"] == []
    assert result["warnings"] == [] and result["deleted_junk"] == []
    assert repo.list_local_media_operation_steps(rerun_id) == []
    assert {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in outputs.values()} == {
        path: (info.st_ino, info.st_mtime_ns) for path, info in identities.items()
    }


@pytest.mark.parametrize(("season_counts", "expected_count"), [((24,), 79), ((47, 47), 292)])
def test_series_sidecars_move_with_episodes_and_only_empty_selected_ancestry_is_removed(
    library, season_counts, expected_count,
):
    selected = library.root / "Intake" / "Release"
    episodes = {}
    season_nfos = {}
    for season, count in enumerate(season_counts, 1):
        directory = "Episodes" if len(season_counts) == 1 else f"Season {season:02d}"
        for number in range(1, count + 1):
            stem = f"Example.Show.S{season:02d}E{number:02d}"
            prefix = f"Intake/Release/{directory}/{stem}"
            video = library.write(f"{prefix}.mkv", f"video-{season}-{number}".encode())
            episodes[video] = (
                library.write(f"{prefix}.nfo", f"nfo-{season}-{number}".encode()),
                library.write(f"{prefix}-thumb.jpg", f"thumb-{season}-{number}".encode()),
            )
        if len(season_counts) > 1:
            season_nfos[library.write(f"Intake/Release/{directory}/season.nfo", directory.encode())] = season
    art_names = ("tvshow.nfo", "fanart.jpg", "poster.jpg", "clearlogo.png",
                 "backdrop.jpg", "background.jpg", *(
                     f"season{season:02d}-poster.jpg" for season in range(1, len(season_counts) + 1)
                 ))
    artwork = {
        library.write(f"Intake/Release/{name}", name.encode()) for name in art_names
    }
    unrelated_empty = library.root / "Unrelated" / "Empty"
    unrelated_empty.mkdir(parents=True)
    select_match = len(season_counts) == 1
    preview = library.preview(selected, select_match=select_match)
    plans = {library.root / item["source_path"]: Path(item["target_path"]) for item in preview["plans"]}
    expected = {path: path.read_bytes() for path in set(episodes) | artwork | season_nfos.keys()
                | {sidecar for group in episodes.values() for sidecar in group}}
    assert len(expected) == expected_count and set(plans) == set(expected)
    assert not preview["pending_confirmations"] and preview["cleanup"] == []
    assert {item["action"] for item in preview["plans"]} == {"move"}
    for video, (nfo, thumb) in episodes.items():
        assert plans[nfo] == plans[video].with_suffix(".nfo")
        assert plans[thumb] == plans[video].with_name(f"{plans[video].stem}-thumb.jpg")
    work_root = plans[next(iter(episodes))].parent.parent
    assert {plans[path] for path in artwork} == {work_root / name for name in art_names}
    for nfo, season in season_nfos.items():
        assert plans[nfo] == work_root / f"Season {season}" / "season.nfo"

    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and result["warnings"] == []
    assert set(result["moved"]) == {str(path) for path in plans.values()}
    assert {source: target.read_bytes() for source, target in plans.items()} == expected
    assert not selected.exists() and selected.parent.is_dir()
    assert unrelated_empty.is_dir() and library.root.is_dir()

    rerun = library.preview(work_root, select_match=select_match)
    assert len(rerun["plans"]) == expected_count
    assert {item["action"] for item in rerun["plans"]} == {"skip"}
    result = library.execute(library.confirm(rerun))
    assert result["moved"] == [] and result["warnings"] == []


def test_sidecar_collision_preserves_source_and_scraped_target_after_repreview(library):
    video = library.write("Release/Example.Show.S01E01.mkv", b"video")
    nfo = library.write("Release/Example.Show.S01E01.nfo", b"incoming episode nfo")
    poster = library.write("Release/poster.jpg", b"incoming series poster")
    unrelated = library.write("Release/Camera.jpg", b"unrelated image")
    preview = library.preview(video.parent)
    targets = {item["role"]: Path(item["target_path"]) for item in preview["plans"]}
    assert targets["nfo"].parent == targets["video"].parent
    assert targets["image"] == targets["video"].parent.parent / "poster.jpg"
    task_id = library.confirm(preview)
    for key in ("nfo", "image"):
        targets[key].parent.mkdir(parents=True, exist_ok=True)
        targets[key].write_bytes(b"existing scraped asset")

    blocked = library.execute(task_id)
    assert blocked["status"] == "requires_manual" and blocked["repreview_required"]
    assert video.read_bytes() == b"video"
    preview = library.preview(video.parent)
    kept = [item for item in preview["plans"] if item["action"] == "skip"]
    assert {item["source_path"] for item in kept} == {
        nfo.relative_to(library.root).as_posix(), poster.relative_to(library.root).as_posix(),
    }
    assert all("占用" in item["note"] for item in kept)
    assert not preview["pending_confirmations"]
    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and result["moved"] == [str(targets["video"])]
    assert {str(nfo), str(poster)}.issubset(result["retained_junk"])
    assert nfo.read_bytes() == b"incoming episode nfo"
    assert poster.read_bytes() == b"incoming series poster"
    assert unrelated.read_bytes() == b"unrelated image"
    assert targets["nfo"].read_bytes() == targets["image"].read_bytes() == b"existing scraped asset"


def test_single_video_keeps_generic_and_other_video_artwork_outside_its_plan(library):
    video = library.write("Release/Example.Show.S01E01.mkv", b"video")
    nfo = library.write("Release/Example.Show.S01E01.nfo", b"nfo")
    episode_image = library.write("Release/Example.Show.S01E01-fanart.jpg", b"fanart")
    other_video = library.write("Release/Example.Show.S01E01-thumb.mp4", b"sibling")
    other_image = library.write("Release/Example.Show.S01E01-thumb.jpg", b"belongs to exact sibling")
    poster = library.write("Release/poster.jpg", b"generic poster")
    preview = library.preview(video)
    assert {library.root / item["source_path"] for item in preview["plans"]} == {video, nfo, episode_image}
    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and len(result["moved"]) == 3
    assert other_video.exists() and other_image.exists() and poster.exists()


def test_mixed_work_directory_keeps_unassigned_artwork_and_moves_episode_nfo(library):
    example = library.write("Mixed/Example.Show.S01E01.mkv", b"example")
    other = library.write("Mixed/Other.Show.S01E01.mkv", b"other")
    artwork = library.write("Mixed/poster.jpg", b"work not known")
    nfo = library.write("Mixed/Example.Show.S01E01.nfo", b"episode nfo")

    def match(filename, *_args, **_kwargs):
        if filename.startswith("Other."):
            return MatchResult(tmdb_id="43", title="Other Show", year="2026", media_type="tv", confidence=1.0)
        return library.scraper.result

    with patch.object(library.scraper, "match", side_effect=match):
        preview = library.preview(example.parent, select_match=False)
        plans = {library.root / item["source_path"]: item for item in preview["plans"]}
        assert plans[artwork]["action"] == "skip"
        assert "所属作品" in plans[artwork]["note"]
        assert plans[nfo]["action"] == "move"
        assert Path(plans[example]["target_path"]).parent != Path(plans[other]["target_path"]).parent
        assert not preview["pending_confirmations"]
        result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and len(result["moved"]) == 3
    assert artwork.read_bytes() == b"work not known"


def test_duplicate_work_artwork_targets_keep_both_sources(library):
    selected = library.root / "Intake"
    left = library.write("Intake/Left/Example.Show.S01E01.mkv", b"first")
    right = library.write("Intake/Right/Example.Show.S01E02.mkv", b"second")
    posters = {
        library.write("Intake/Left/poster.jpg", b"first poster"),
        library.write("Intake/Right/poster.jpg", b"second poster"),
    }
    preview = library.preview(selected, select_match=False)
    plans = {library.root / item["source_path"]: item for item in preview["plans"]}
    assert all(plans[poster]["action"] == "skip" and "同一目标" in plans[poster]["note"] for poster in posters)
    assert not preview["pending_confirmations"]
    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and len(result["moved"]) == 2
    assert not left.exists() and not right.exists()
    assert {poster.read_bytes() for poster in posters} == {b"first poster", b"second poster"}


def test_season_nfo_stays_in_source_when_episodes_target_different_seasons(library):
    first = library.write("Mixed/Example.Show.S01E01.mkv", b"first season")
    library.write("Mixed/Example.Show.S02E01.mkv", b"second season")
    nfo = library.write("Mixed/season.nfo", b"ambiguous season descriptor")
    preview = library.preview(first.parent, select_match=False)
    sidecar = next(item for item in preview["plans"] if item["source_path"] == "Mixed/season.nfo")
    assert sidecar["action"] == "skip" and "唯一季目录" in sidecar["note"]
    assert sidecar["target_path"] == str(nfo)
    assert not preview["pending_confirmations"]
    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed" and len(result["moved"]) == 2
    assert nfo.read_bytes() == b"ambiguous season descriptor"
    assert str(nfo) in result["retained_junk"]


def test_canonical_directory_still_renames_noncanonical_basename(library):
    video = library.write("Example.Show.S01E01.mkv", b"video")
    subtitle = library.write("Example.Show.S01E01.en.srt", b"subtitle")
    initial = library.preview(video)
    canonical = Path(initial["plans"][0]["target_path"])
    canonical.parent.mkdir(parents=True)
    video = video.rename(canonical.parent / video.name)
    subtitle = subtitle.rename(canonical.parent / subtitle.name)

    preview = library.preview(video)
    assert {item["action"] for item in preview["plans"]} == {"move"}
    assert {Path(item["target_path"]).parent for item in preview["plans"]} == {video.parent}
    result = library.execute(library.confirm(preview))
    assert result["status"] == "completed"
    assert len(result["moved"]) == 2
    assert canonical.read_bytes() == b"video" and not video.exists() and not subtitle.exists()


@pytest.mark.parametrize("occupant", ["video", "subtitle", "dangling-link"])
def test_existing_targets_reject_pending_ticket_without_overwrite(library, occupant):
    video = library.write("Loose/Example.Show.S01E01.mkv", b"larger-incoming-file")
    subtitle = library.write("Loose/Example.Show.S01E01.zh.ass", b"incoming-subtitle")
    preview = library.preview(video)
    task_id = library.confirm(preview)
    role = "video" if occupant != "subtitle" else "subtitle"
    target = next(Path(item["target_path"]) for item in preview["plans"] if item["role"] == role)
    target.parent.mkdir(parents=True)
    if occupant == "dangling-link":
        target.symlink_to(target.parent / "not-present")
    else:
        target.write_bytes(b"owned")

    current = library.preview(video)
    assert current["pending_confirmations"]
    assert "原地整理" in current["pending_confirmations"][0]["reason"]
    assert all(item["action"] != "replace" for item in current["plans"])
    result = library.execute(task_id)
    assert result["status"] == "requires_manual" and result["repreview_required"]
    assert video.read_bytes() == b"larger-incoming-file"
    assert subtitle.read_bytes() == b"incoming-subtitle"
    if occupant == "dangling-link":
        assert target.is_symlink() and target.readlink().name == "not-present"
    else:
        assert target.read_bytes() == b"owned"
    assert repo.list_local_media_operation_steps(task_id) == []


def test_another_version_and_same_destination_batch_need_review(library):
    first = library.write("Loose/A/Example.Show.S01E01.mkv", b"larger-incoming-file")
    initial = library.preview(first)
    canonical = Path(initial["plans"][0]["target_path"])
    canonical.parent.mkdir(parents=True)
    alternate = canonical.with_suffix(".mp4")
    alternate.write_bytes(b"old")
    assert library.preview(first)["pending_confirmations"]
    assert alternate.read_bytes() == b"old" and not canonical.exists()
    alternate.unlink()

    second = library.write("Loose/B/Example.Show.S01E01.mkv", b"second")
    duplicate = library.preview(first.parent.parent, select_match=False)
    assert duplicate["pending_confirmations"]
    assert first.read_bytes() == b"larger-incoming-file" and second.read_bytes() == b"second"
    assert not canonical.exists()


@pytest.mark.parametrize("occupied", ["file", "symlink"])
def test_occupant_inserted_after_revalidation_is_preserved(library, occupied):
    video = library.write("Loose/Example.Show.S01E01.mkv", b"video")
    subtitle = library.write("Loose/Example.Show.S01E01.en.srt", b"subtitle")
    preview = library.preview(video)
    task_id = library.confirm(preview)
    target_video, target_subtitle = [Path(item["target_path"]) for item in preview["plans"]]
    redirect = library.root / "redirected.srt"
    execute = LocalMoveTransaction.execute

    def insert_occupant(transaction, plans):
        target_subtitle.parent.mkdir(parents=True)
        if occupied == "file":
            target_subtitle.write_bytes(b"late arrival")
        else:
            target_subtitle.symlink_to(redirect)
        return execute(transaction, plans)

    with patch.object(LocalMoveTransaction, "execute", new=insert_occupant), pytest.raises(LocalMoveError):
        library.execute(task_id)
    assert video.read_bytes() == b"video" and subtitle.read_bytes() == b"subtitle"
    assert not target_video.exists() and not redirect.exists()
    if occupied == "file":
        assert target_subtitle.read_bytes() == b"late arrival"
    else:
        assert target_subtitle.is_symlink() and target_subtitle.readlink() == redirect


@pytest.mark.parametrize("entry", ["selected-video", "auto-directory", "legacy-ambiguous"])
def test_interrupted_manual_move_can_retry_only_after_all_files_are_restored(library, monkeypatch, entry):
    select_match = entry != "auto-directory"
    video = library.write("Loose/Example.Show.S01E01.mkv", b"video")
    subtitle = library.write("Loose/Example.Show.S01E01.en.srt", b"subtitle")
    originals = {video: b"video", subtitle: b"subtitle"}
    unrelated_empty = library.root / "Keep this directory"
    unrelated_empty.mkdir()
    preview = library.preview(video if select_match else video.parent, select_match=select_match)
    task_id = library.confirm(preview)
    if entry == "legacy-ambiguous":
        rules = json.loads(preview["rules_snapshot"])
        rules.pop("local_media_preview_candidate")
        assert repo.update_local_media_task(task_id, rules_snapshot=json.dumps(rules))
    targets = {library.root / item["source_path"]: Path(item["target_path"]) for item in preview["plans"]}
    move_one = LocalMoveTransaction._move_one

    def interrupt_during_move(transaction, plan, index):
        moved = move_one(transaction, plan, index)
        if index == (1 if select_match else 2):
            raise SystemExit("interrupted between file moves")
        return moved

    with monkeypatch.context() as fault:
        fault.setattr(LocalMoveTransaction, "_move_one", interrupt_during_move)
        with pytest.raises(SystemExit, match="between file moves"):
            library.execute(task_id)
    missing, restored = (video, subtitle) if select_match else (subtitle, video)
    if not select_match:
        targets[video].rename(video)
    assert not missing.exists() and targets[missing].read_bytes() == originals[missing]
    assert restored.read_bytes() == originals[restored] and not targets[restored].exists()
    old_steps = [dict(row) for row in repo.list_local_media_operation_steps(task_id)]
    assert [step["status"] for step in old_steps] == ["completed"] * (1 if select_match else 2)
    db.init_db()
    library.service.close()
    library.service = LocalMediaService(scraper=cast(TMDBScraper, library.scraper))

    with pytest.raises(ValueError, match="不能修改运行配置"):
        repo.update_local_media_source(library.source_id, mode="preview_only")
    assert not repo.reset_local_media_task(task_id)
    assert repo.reset_local_media_task(task_id, confirm_interrupted_write=True)
    assert library.execute(task_id)["status"] == "requires_manual"
    assert not missing.exists() and targets[missing].read_bytes() == originals[missing]
    assert restored.read_bytes() == originals[restored] and not targets[restored].exists()
    assert [dict(row) for row in repo.list_local_media_operation_steps(task_id)] == old_steps

    targets[missing].rename(missing)
    residue = LocalMoveTransaction(
        [library.root], [library.root], operation_token=old_steps[0]["operation_token"],
    )._temporary_path(targets[missing], "partial")
    residue.write_bytes(b"leftover copy")
    assert repo.reset_local_media_task(task_id, confirm_interrupted_write=True)
    blocked = library.execute(task_id)
    assert blocked["status"] == "requires_manual" and "临时文件残留" in blocked["reason"]
    assert residue.read_bytes() == b"leftover copy"
    assert [dict(row) for row in repo.list_local_media_operation_steps(task_id)] == old_steps
    assert all(path.read_bytes() == data and not targets[path].exists() for path, data in originals.items())
    residue.unlink()

    saved = repo.get_local_media_task(task_id)
    assert saved is not None
    assert repo.reset_local_media_task(task_id, confirm_interrupted_write=True)
    with patch.object(library.service, "preview", wraps=library.service.preview) as replan:
        result = library.execute(task_id)
    if entry == "legacy-ambiguous":
        assert result["status"] == "requires_manual" and "缺少原预览的识别输入" in result["reason"]
        replan.assert_not_called()
        after = repo.get_local_media_task(task_id)
        assert after is not None
        assert (after.operation_token, after.snapshot_digest, after.rules_snapshot) == (
            saved.operation_token, saved.snapshot_digest, saved.rules_snapshot,
        )
        assert [dict(row) for row in repo.list_local_media_operation_steps(task_id)] == old_steps
        assert all(path.read_bytes() == data and not targets[path].exists() for path, data in originals.items())
        return
    replan.assert_called_once()
    assert replan.call_args.args[2:4] == ("42" if select_match else "", "tv")
    assert result["status"] == "completed", result
    assert set(result["moved"]) == {str(path) for path in targets.values()}
    assert all(not path.exists() and targets[path].read_bytes() == data for path, data in originals.items())
    assert unrelated_empty.is_dir() and video.parent.is_dir() == select_match
    steps = [dict(row) for row in repo.list_local_media_operation_steps(task_id)]
    assert steps[:len(old_steps)] == old_steps
    assert [step["status"] for step in steps[len(old_steps):]] == ["completed", "completed"]
    assert len({step["operation_token"] for step in steps}) == 2


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "external"])
def test_retry_replays_auto_preview_after_companion_failure(library, monkeypatch, in_place):
    if not in_place:
        external = library.root.parent / "external"
        external.mkdir()
        library.configure(("tv", external))
    video = library.write("Loose/Example.Show.S01E01.mkv", b"video")
    subtitle = library.write("Loose/Example.Show.S01E01.en.srt", b"subtitle")
    originals = {video: b"video", subtitle: b"subtitle"}
    failure_path = subtitle
    if in_place:
        nfo = library.write("Loose/Example.Show.S01E01.nfo", b"episode metadata")
        originals[nfo] = b"episode metadata"
        failure_path = nfo
    preview = library.preview(video.parent, select_match=False)
    targets = {library.root / item["source_path"]: Path(item["target_path"]) for item in preview["plans"]}
    assert set(targets) == set(originals)
    task_id = library.confirm(preview)
    move_one = LocalMoveTransaction._move_one

    def fail_companion(transaction, plan, index):
        if plan.source.path == failure_path:
            assert targets[video].read_bytes() == b"video" and not video.exists()
            raise OSError("temporary companion write failure")
        return move_one(transaction, plan, index)

    with monkeypatch.context() as fault:
        fault.setattr(LocalMoveTransaction, "_move_one", fail_companion)
        with pytest.raises(LocalMoveError, match="temporary companion write failure"):
            library.execute(task_id)
    failed = repo.get_local_media_task(task_id)
    assert failed is not None and failed.status == "failed" and failed.tmdb_id == "42"
    old_steps = [dict(row) for row in repo.list_local_media_operation_steps(task_id)]
    assert [step["status"] for step in old_steps] == ["rolled_back"] * (len(originals) - 1)
    assert all(path.read_bytes() == data and not targets[path].exists() for path, data in originals.items())

    library.service.close()
    library.service = LocalMediaService(scraper=cast(TMDBScraper, library.scraper))
    with pytest.raises(ValueError, match="重新生成预览"):
        repo.reset_local_media_task(task_id, tmdb_id="88")
    assert repo.get_local_media_task(task_id) == failed
    assert repo.reset_local_media_task(task_id)
    assert repo.claim_local_media_task(task_id)
    result = library.execute(task_id)
    assert result["status"] == "completed", result
    assert set(result["moved"]) == {str(path) for path in targets.values()}
    assert all(not path.exists() and targets[path].read_bytes() == data for path, data in originals.items())
    steps = [dict(row) for row in repo.list_local_media_operation_steps(task_id)]
    assert steps[:len(old_steps)] == old_steps
    assert [step["status"] for step in steps[len(old_steps):]] == ["completed"] * len(originals)


@pytest.mark.parametrize("trigger,frozen", [("qb_completed", False), ("scan", False), ("scan", True)])
def test_unconfirmed_legacy_queue_cannot_write_into_same_root(library, trigger, frozen):
    video = library.write("Loose/Example.Show.S01E01.mkv", b"episode")
    external = library.root.parent / "external"
    external.mkdir()
    library.configure(("tv", external), enabled=True)
    qb_hash = "test-qb" if trigger == "qb_completed" else ""
    task_id, _ = repo.admit_local_media_task(library.source_id, qb_hash, str(video), trigger=trigger)
    repo.update_local_media_task(task_id, status="failed", error="old target unavailable")
    library.configure(("tv", library.root))
    assert repo.reset_local_media_task(task_id)
    if frozen:
        # 旧式候选确认只冻结来源，不能授权后改成原地的目标。
        inspection = library.service.inspect_source("admin", library.source_id, video)
        repo.update_local_media_task(
            task_id, snapshot_digest=inspection["digest"], tmdb_id="42", media_type="tv", confirmation_actor="human",
        )
    qb = Mock()
    with patch.object(library.service, "inspect_source", wraps=library.service.inspect_source) as inspect:
        assert library.service.prepare_task("admin", task_id)["status"] == "requires_manual"
        result = library.execute(task_id, qb=qb if qb_hash else None)
    assert result["status"] == "requires_manual" and result["repreview_required"]
    inspect.assert_not_called()
    assert qb.mock_calls == []
    assert video.read_bytes() == b"episode" and list(external.iterdir()) == []
    assert repo.list_local_media_operation_steps(task_id) == []


@pytest.mark.parametrize("already_placed", [False, True])
def test_explicit_repreview_retains_existing_qb_protection(library, already_placed):
    video = library.write("Loose/Example.Show.S01E01.mkv", b"episode")
    if already_placed:
        placed = Path(library.preview(video)["plans"][0]["target_path"])
        placed.parent.mkdir(parents=True)
        video = video.rename(placed)
    external = library.root.parent / "external"
    external.mkdir()
    library.configure(("tv", external), enabled=True)
    qb_state = qb_torrent_at(video, "test-qb")
    old, _ = repo.admit_local_media_task(
        library.source_id, qb_state.hash, str(video), trigger="qb_completed",
        qb_identity=qb_torrent_identity(qb_state, QB_FIXTURE_URL),
    )
    repo.update_local_media_task(old, status="failed", error="old target unavailable")
    library.configure(("tv", library.root))
    preview = library.preview(video)
    assert library.confirm(preview) == old
    qb = Mock(url=QB_FIXTURE_URL)
    qb.list_torrents.return_value = [qb_state]
    qb.get_torrent_files.return_value = qb_fixture_files(video, qb_state)

    def pause(_hash):
        assert video.exists()
        qb_state.state = "stoppedUP"

    def retire(_hash, *, delete_files):
        assert not delete_files and not video.exists()
        qb.list_torrents.return_value = []

    qb.pause_torrents.side_effect = pause
    qb.delete_torrents.side_effect = retire
    result = library.execute(old, qb=qb)
    assert result["status"] == "completed"
    if already_placed:
        assert qb.mock_calls == [] and result["moved"] == [] and video.exists()
    else:
        qb.pause_torrents.assert_called_once_with("test-qb")
        qb.delete_torrents.assert_called_once_with("test-qb", delete_files=False)
        qb.resume_torrents.assert_not_called()


def test_external_preview_cannot_authorize_later_in_place_execution(library):
    video = library.write("Loose/Example.Show.S01E01.mkv", b"episode")
    external = library.root.parent / "external"
    external.mkdir()
    library.configure(("tv", external))
    old_preview = library.preview(video)
    library.configure(("tv", library.root))
    task_id = library.confirm(old_preview)
    result = library.execute(task_id)
    assert result["status"] == "requires_manual" and result["repreview_required"]
    assert video.read_bytes() == b"episode" and list(external.iterdir()) == []
    assert repo.list_local_media_operation_steps(task_id) == []


def test_relative_legacy_target_cannot_alias_the_source_root(library, monkeypatch):
    video = library.write("Example.Show.S01E01.mkv", b"video")
    monkeypatch.chdir(library.root.parent)
    library.target("tv", Path(library.root.name))
    with pytest.raises(PathMappingError, match="不能相同"):
        library.preview(video)
    assert video.read_bytes() == b"video"


def test_group_symlink_cannot_extend_the_inspected_scope(library):
    video = library.write("Example.Show.S01E01.mkv", b"video")
    alias = library.root / "selected-group"
    alias.symlink_to(library.root, target_is_directory=True)
    with (
        patch.object(LocalFilesystemAdapter, "_walk_files", wraps=LocalFilesystemAdapter._walk_files) as walk,
        pytest.raises(PathMappingError),
    ):
        library.service.inspect_source("admin", library.source_id, alias)
    walk.assert_not_called()
    assert video.read_bytes() == b"video"


@pytest.mark.parametrize("category,genre,media_type,classification", [
    ("tv", 16, "tv", "动漫"), ("tv", 99, "tv", "纪录片"), ("movie", 99, "movie", "纪录片"),
    ("anime", 28, "tv", "剧集"), ("anime", 28, "movie", "电影"),
])
def test_dedicated_target_rejects_fallback_classification(library, category, genre, media_type, classification):
    external = library.root.parent / "dedicated"
    external.mkdir()
    library.configure((category, external))
    video = library.write("Example.Show.S01E01.mkv" if media_type == "tv" else "Example.Show.2026.mkv", b"video")
    library.scraper.result.media_type = media_type
    with patch.object(library.scraper, "get_detail", return_value={"genres": [{"id": genre}]}):
        preview = library.preview(video)
    assert preview["status"] == "requires_manual"
    assert f"识别分类为{classification}" in preview["reason"]
    assert preview["plans"] == [] and list(external.iterdir()) == [] and video.exists()


@pytest.mark.parametrize("categories,selected", [
    (("anime", "tv", "default"), "anime"), (("tv", "default"), "tv"),
    (("movie", "default"), "default"), (("default",), "default"),
])
def test_general_and_historical_multiple_targets_keep_main_category_routing(library, categories, selected):
    paths = {category: library.root.parent / category for category in categories}
    for path in paths.values():
        path.mkdir()
    library.configure(*paths.items())
    video = library.write("Example.Show.S01E01.mkv", b"video")
    with patch.object(library.scraper, "get_detail", return_value={"genres": [{"id": 16}]}):
        preview = library.preview(video)
    plan = Path(preview["plans"][0]["target_path"])
    assert plan.is_relative_to(paths[selected])
    parts = plan.relative_to(paths[selected]).parts
    assert (parts[0] == "动漫") is (selected == "default")
    assert parts[-2] == "Season 1"


@pytest.mark.parametrize("case", ["self", "other-source", "same-source", "same-target", "replace", "retire"])
def test_move_transaction_rejects_conflicting_batch_before_any_file_step(library, case):
    first = library.write("a.mkv", b"first")
    second = library.write("b.mkv", b"second")
    existing = library.write("existing.mkv", b"existing library file")
    output = library.root / "output.mkv"
    adapter = LocalFilesystemAdapter(library.root)
    first_plan = LocalMovePlan(adapter.snapshot(first), output, "video", "a")
    second_plan = LocalMovePlan(adapter.snapshot(first if case == "same-source" else second), {
        "self": second, "other-source": first, "same-target": output,
        "same-source": library.root / "second-output.mkv",
        "replace": existing, "retire": library.root / "new-name.mkv",
    }[case], "video", "b", action="replace" if case in {"replace", "retire"} else "move",
        retire_target=existing if case == "retire" else None,
    )
    transaction = LocalMoveTransaction([library.root], [library.root])
    with patch.object(transaction, "_record_step", wraps=transaction._record_step) as record, pytest.raises(LocalMoveError):
        transaction.execute([first_plan, second_plan])
    record.assert_not_called()
    assert first.read_bytes() == b"first" and second.read_bytes() == b"second"
    assert existing.read_bytes() == b"existing library file" and not output.exists()
