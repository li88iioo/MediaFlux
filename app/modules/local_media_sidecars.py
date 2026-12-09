"""从同级文件名和已确认的视频计划推导本地原地整理的附属文件归属。"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.modules.organize_postprocess import MEDIA_ARTWORK_SUFFIXES, companion_target_name

if TYPE_CHECKING:
    from app.modules.local_storage import LocalFileSnapshot


_IMAGE_TAIL = re.compile(r"(.+)[. _-]([a-z]+)\Z")
_SEASON_POSTER = re.compile(r"season([0-9]{1,2})-poster\Z")
_SEASON_DIRECTORY = re.compile(r"(?:season\s*[0-9]+|s[0-9]{1,2}|第\s*[0-9]+\s*季)\Z", re.I)
_WORK_ARTWORK = (MEDIA_ARTWORK_SUFFIXES - {"thumb", "thumbnail", "disc", "discart"}) | {"background"}
_SEASON_NFO = "season.nfo"
_WORK_NFO_TYPES = {"tvshow.nfo": "tv", "movie.nfo": "movie", _SEASON_NFO: "tv"}


@dataclass(frozen=True)
class InPlaceVideoPlacement:
    target: Path
    work_root: Path
    identity: tuple[str, str]
    season: int | None
    media_group: str


@dataclass(frozen=True)
class InPlaceSidecar:
    source: LocalFileSnapshot
    target: Path
    media_group: str = ""
    retained_reason: str = ""


def _is_work_sidecar(path: Path, role: str) -> bool:
    if role == "nfo":
        return path.name.lower() in _WORK_NFO_TYPES
    stem = path.stem.lower()
    return role == "image" and (stem in _WORK_ARTWORK or bool(_SEASON_POSTER.fullmatch(stem)))


def sidecar_video_stems(path: Path, role: str) -> tuple[str, ...]:
    """同 stem 优先，再识别前有明确分隔符的图片语义尾缀。"""
    if role not in {"nfo", "image"} or _is_work_sidecar(path, role):
        return ()
    stem = path.stem.lower()
    tail = _IMAGE_TAIL.fullmatch(stem) if role == "image" else None
    if tail and tail[2] in MEDIA_ARTWORK_SUFFIXES:
        return stem, tail[1]
    return (stem,)


def sidecar_video_owners(path: Path, role: str, directory_videos: dict[str, list[Path]]) -> list[Path]:
    return next(
        (directory_videos[stem] for stem in sidecar_video_stems(path, role) if stem in directory_videos),
        [],
    )


def plan_in_place_sidecars(
    snapshots: list[LocalFileSnapshot],
    videos: dict[Path, InPlaceVideoPlacement],
    *,
    source_root: Path,
    include_work_sidecars: bool,
) -> list[InPlaceSidecar]:
    """已核验的视频决定归档目录，无法唯一归属的已知附属文件留在来源。"""
    sidecars = [item for item in snapshots if item.size > 0 and item.role in {"nfo", "image"}]
    if not sidecars:
        return []
    work_dirs = {
        item.path.parent for item in sidecars
        if include_work_sidecars and _is_work_sidecar(item.path, item.role)
    }
    sibling_videos: dict[Path, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    work_videos: dict[Path, list[Path]] = {directory: [] for directory in work_dirs}
    for item in snapshots:
        if item.role != "video":
            continue
        path = item.path
        sibling_videos[path.parent][path.stem.lower()].append(path)
        if work_dirs:
            for parent in path.parents:
                if parent == source_root:
                    break
                if parent in work_dirs:
                    work_videos[parent].append(path)

    plans: list[InPlaceSidecar] = []
    for sidecar in sidecars:
        path = sidecar.path
        owners = sidecar_video_owners(path, sidecar.role, sibling_videos.get(path.parent, {}))
        if len(owners) > 1:
            plans.append(InPlaceSidecar(sidecar, path, retained_reason="对应视频不唯一，附属文件保留在来源"))
        elif owners:
            placement = videos.get(owners[0])
            if placement is None:
                plans.append(InPlaceSidecar(sidecar, path, retained_reason="对应视频没有可执行计划，附属文件保留在来源"))
            else:
                target = placement.target.with_name(companion_target_name(
                    owners[0].name, placement.target.name, path.name,
                ))
                plans.append(InPlaceSidecar(sidecar, target, placement.media_group))
        elif path.parent in work_dirs and _is_work_sidecar(path, sidecar.role):
            plans.append(_plan_work_sidecar(sidecar, work_videos[path.parent], videos))
    return plans


def _plan_work_sidecar(
    sidecar: LocalFileSnapshot, owners: list[Path], videos: dict[Path, InPlaceVideoPlacement],
) -> InPlaceSidecar:
    path = sidecar.path
    placements = [videos[source] for source in owners if source in videos]
    if not placements or len(placements) != len(owners) or len({
        (item.work_root, item.identity) for item in placements
    }) != 1:
        return InPlaceSidecar(sidecar, path, retained_reason="无法唯一确认所属作品，附属文件保留在来源")
    placement = placements[0]
    media_type, identity = placement.identity
    required_type = _WORK_NFO_TYPES.get(path.name.lower())
    if not identity or (required_type and required_type != media_type):
        return InPlaceSidecar(sidecar, path, retained_reason="附属文件的作品类型或归属未核实，已保留")
    if path.name.lower() == _SEASON_NFO:
        target_dir = placement.target.parent
        seasons = {(item.season, item.target.parent) for item in placements}
        if len(seasons) != 1 or placement.season is None or target_dir == placement.work_root:
            return InPlaceSidecar(sidecar, path, retained_reason="来源视频未对应唯一季目录，季级 NFO 已保留")
        return InPlaceSidecar(sidecar, target_dir / path.name, placement.media_group)
    season_poster = _SEASON_POSTER.fullmatch(path.stem.lower())
    if season_poster and (
        media_type != "tv" or not any(item.season == int(season_poster[1]) for item in placements)
    ):
        return InPlaceSidecar(sidecar, path, retained_reason="附属文件的季号未核实，已保留")
    if not season_poster and sidecar.role == "image" and media_type == "tv" and (
        _SEASON_DIRECTORY.fullmatch(path.parent.name)
        or any(item.target.parent == path.parent and item.work_root != path.parent for item in placements)
    ):
        return InPlaceSidecar(sidecar, path, retained_reason="图片可能属于单季，已保留在来源")
    return InPlaceSidecar(sidecar, placement.work_root / path.name, placement.media_group)
