"""批量磁力的本地识别、归档提示与版本推荐。"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace

from app import database as db
from app.indexers.models import IndexerMediaSearchRequest
from app.indexers.ranking import release_title_matches_media
from app.indexers.release import parse_indexer_release_numbering
from app.modules.episode_resource_ranking import _tag_score
from app.modules.local_media_outcomes import LOCAL_PREVIEW_WARNING
from app.modules.media_identity import parse_episode_label
from app.modules.media_preferences import (
    owner_media_preferences,
    resource_preference_match,
)
from app.modules.media_probe import infer_media_profile
from app.modules.offline import DEFAULT_VIDEO_EXTS
from app.modules.organize_postprocess import SUBTITLE_EXTS
from app.modules.recognition.cleaner import (
    _CLASSIFIED_ANIMATION_KINDS,
    _comparison_key,
    normalize_release_brackets,
)
from app.modules.recognition.resolver import _resolve_explicit_tmdb_marker
from app.modules.scraper import (
    _low_information_query,
    extract_recognition_context,
    parse_release_position,
)
from app.modules.special_media import is_sample_media_path
from app.modules.subtitle_identity import SubtitleIdentity
from app.repositories.download_requests import safe_download_text, usable_download_title
from app.repositories.media_experience import default_media_preferences

_CLASSIFIED_TITLE = re.compile(r"^\[[^\[\]]+\]\[([^\[\]]+)\]\[([^\[\]]+)\]")
_GENERIC_TITLE = re.compile(r"(?:sample|video|movie|episode|file|[0-9]+)(?:[ ._-]*[0-9]+)?", re.IGNORECASE)
_HINT_HEADER = re.compile(
    r"^\s*【(?P<title>[^【】()（）]+?)\s+(?P<position>S\d{1,3}E\d{1,4})"
    r"\s*(?:[（(](?P<version>[^【】]*)[）)])?\s*】", re.IGNORECASE,
)
_VERSION_LABEL_NOISE = re.compile(
    r"[a-z][a-z0-9+.-]*://|magnet:\?|\bwww\."
    r"|\b[a-z0-9-]+\.(?:com|net|org|cn|io|tv|vip|top|xyz|site|cc|test|invalid)\b"
    r"|广告|廣告|推广|推廣|网址|網址|链接|連結|扫码|掃碼|关注|關注|加群|进群|進群|群号|公众号|公眾號",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Release:
    name: str
    title: str = ""
    year: str = ""
    tmdb_id: str = ""
    season: int | None = None
    episode: int | None = None
    end: int | None = None
    end_season: int | None = None
    tv: bool = False
    ambiguous: bool = False

    @property
    def single_episode(self) -> bool:
        return (not self.ambiguous and self.episode is not None
                and self.end in (None, self.episode) and self.end_season in (None, self.season))

    @property
    def label(self) -> str:
        season = f"S{self.season:02d}" if self.season is not None else ""
        if self.episode is None:
            return season if not self.ambiguous else ""
        end_season = f"S{self.end_season:02d}" if self.end_season not in (None, self.season) else ""
        end = f"–{end_season}E{self.end:02d}" if self.end is not None and not self.single_episode else ""
        return f"{season}E{self.episode:02d}{end}"


def _title(value: str) -> str:
    title = safe_download_text(value, limit=max(1, len(value)), fallback="")
    if usable_download_title(title) and not _low_information_query(title) and not _GENERIC_TITLE.fullmatch(title):
        return title
    return ""


def _parse(name: str, parent: str = "") -> _Release:
    name = normalize_release_brackets(unicodedata.normalize("NFKC", name))
    context = extract_recognition_context(name, parent)
    title = _title(context.normalized_title)
    numbering = parse_indexer_release_numbering(name)
    position = numbering.position
    file_position = parse_release_position(name, file_context=True, infer_unnumbered_special=False)
    episode = file_position["episode"]
    conflicting_episode = (numbering.verified_position(target_season=None) is None
                           or (episode is not None and position["episode"] not in (None, episode)))
    season = position["season"] if position["season"] is not None else file_position["season"]
    if season is None and parent and episode == context.episode:
        season = context.season
    # 仅接受现有严格匹配器确认的分类发布名，保留真实片名里的「国漫」等字样。
    classified = _CLASSIFIED_TITLE.match(name)
    if classified and classified[1] in _CLASSIFIED_ANIMATION_KINDS and episode is not None:
        primary = _title(extract_recognition_context(classified[2]).normalized_title)
        if primary and primary != title and release_title_matches_media(name, IndexerMediaSearchRequest.create(
            title=primary, media_type="tv", season=season, episode=episode,
        )):
            title = primary
    tmdb_id, conflict = _resolve_explicit_tmdb_marker(f"{parent}/{name}", nearest_first=True)
    return _Release(
        name=name, title=title, year=context.filename_year or context.folder_year,
        tmdb_id=tmdb_id, season=season if not conflicting_episode else None,
        episode=episode if not conflicting_episode else None,
        end=position["episode_end"] or file_position["episode_end"], end_season=position.get("season_end"),
        tv=context.media_type == "tv" or episode is not None,
        ambiguous=conflict or conflicting_episode,
    )


def _same_title(left: _Release, right: _Release) -> bool:
    return bool(left.title and right.title and _comparison_key(left.title) == _comparison_key(right.title))


def _compatible(left: _Release, right: _Release) -> bool:
    return not ((left.year and right.year and left.year != right.year)
                or (left.tmdb_id and right.tmdb_id and left.tmdb_id != right.tmdb_id))


def _fill_from_metadata(video: _Release, metadata: _Release, *, attached: bool) -> _Release:
    """发布名附在同一磁力上，附近说明还须与文件自身的片名和集号相符。"""
    if video.ambiguous or metadata.ambiguous or not metadata.title or not _compatible(video, metadata):
        return video
    if video.title and not _same_title(video, metadata):
        return video
    if not attached and not (_same_title(video, metadata) and video.single_episode and metadata.single_episode
                             and video.episode == metadata.episode):
        return video
    if video.episode is not None and metadata.episode not in (None, video.episode):
        return video
    if video.season is not None and metadata.season not in (None, video.season):
        return video
    season = metadata.season if (
        video.season is None and video.single_episode and metadata.single_episode and video.episode == metadata.episode
    ) else video.season
    # 附在磁力上的 dn 可补标题和年份。附近文本的作用仅限已核对集号的季号。
    return replace(video, title=video.title or metadata.title,
                   year=video.year or (metadata.year if attached else ""), season=season)


def _hint_header(text: str) -> tuple[_Release | None, str]:
    match = _HINT_HEADER.match(text)
    if not match or not (title := _title(match["title"])) or not (position := parse_episode_label(match["position"])):
        return None, ""
    version = match["version"] or ""
    normalized = unicodedata.normalize("NFKC", version)
    if _VERSION_LABEL_NOISE.search(normalized):
        version = ""
    return _Release("", title, season=position[0], episode=position[1], tv=True), safe_download_text(
        version, limit=40, fallback="",
    )


def _suggested_titles(versions: list[tuple[dict, _Release, int | None, _Release | None]]) -> dict[int, str]:
    """同一首个说明标题仅关联同位置的实文件，且需要至少一个文件中的同名佐证。"""
    buckets: dict[tuple[str, int | None, int | None], list[tuple[int, str, bool]]] = defaultdict(list)
    for item, release, _, header in versions:
        if not header or not release.single_episode or (release.season, release.episode) != (header.season, header.episode):
            continue
        name, hint = _comparison_key(release.title), _comparison_key(header.title)
        anchored = bool(hint and f" {hint} " in f" {name} ")
        # 可关联同名双语发布和仅用拉丁名称发布。另一段不同的中日韩名称不借标题合并。
        if anchored or (name and name.isascii() and not hint.isascii()):
            buckets[hint, header.season, header.episode].append((item["id"], header.title, anchored))
    return {
        item_id: title
        for matches in buckets.values() if len(matches) > 1 and any(anchored for _, _, anchored in matches)
        for item_id, title, _ in matches
    }


def _archive_history(releases: list[_Release]) -> list[tuple[_Release, str]]:
    """整批一次读取精确片名或 TMDB 身份范围内的本地成功记录。"""
    titles = {release.title for release in releases if release.title and not release.ambiguous}
    identities = {release.tmdb_id for release in releases if release.tmdb_id and not release.ambiguous}
    if not (titles or identities):
        return []
    args = (json.dumps(sorted(titles), ensure_ascii=False), json.dumps(sorted(identities)))
    try:
        with db.readonly_connection(db.resolve_db_path(), timeout=0.25) as conn:
            cloud = conn.execute("""
                SELECT l.title, l.year, l.tmdb_id, l.media_type, l.season, l.episode, l.original_name
                FROM organize_log l
                WHERE l.status='success' AND l.legacy_incomplete=0 AND l.file_id<>'' AND l.new_path<>''
                  AND l.operation_type IN ('organize','reorganize') AND l.media_type IN ('movie','tv')
                  AND (l.title COLLATE NOCASE IN (SELECT value FROM json_each(?))
                       OR l.tmdb_id IN (SELECT value FROM json_each(?)))
                  AND NOT EXISTS (
                    SELECT 1 FROM organize_log newer WHERE newer.source=l.source AND newer.file_id=l.file_id
                    AND newer.id>l.id AND newer.status IN ('success','reverted','deleted')
                  )
                GROUP BY l.title, l.year, l.tmdb_id, l.media_type, l.season, l.episode, l.original_name
            """, args).fetchall()
            local = conn.execute("""
                SELECT DISTINCT t.title, t.year, t.tmdb_id, t.media_type, i.target_path, i.source_path
                FROM local_media_tasks t JOIN local_media_task_items i ON i.task_id=t.id AND i.owner=t.owner
                WHERE t.owner='admin' AND t.status='completed' AND t.error='' AND instr(t.warning, ?)=0
                  AND t.media_type IN ('movie','tv') AND i.role='video' AND i.target_path<>''
                  AND (t.title COLLATE NOCASE IN (SELECT value FROM json_each(?))
                       OR t.tmdb_id IN (SELECT value FROM json_each(?)))
                  AND ((i.action='skip' AND i.source_path=i.target_path) OR (
                    i.action IN ('move','replace') AND EXISTS (
                      SELECT 1 FROM local_media_operation_steps s
                      WHERE s.task_id=t.id AND s.operation_token=t.operation_token AND s.status='completed'
                        AND s.source_path=i.source_path AND s.target_path=i.target_path
                        AND s.action IN ('rename','replace','copy_verify_delete')
                    )
                  ))
            """, (LOCAL_PREVIEW_WARNING, *args)).fetchall()
    except sqlite3.Error:
        return []
    histories = [
        (_Release("", title or "", year or "", identity or "", season, episode, tv=(kind == "tv")), original or "")
        for title, year, identity, kind, season, episode, original in cloud
    ]
    for title, year, identity, kind, target, original in local:
        # 本地任务可能包含多集，逐视频使用归档目标名的确切集号。
        name = target.replace("\\", "/").rsplit("/", 1)[-1]
        position = parse_release_position(name, file_context=True, infer_unnumbered_special=False)
        histories.append((_Release("", title or "", year or "", identity or "", position["season"],
                                   position["episode"], position["episode_end"], tv=(kind == "tv")), original))
    return histories


def _verified_archive(video: _Release, history: list[tuple[_Release, str]]) -> tuple[_Release, bool]:
    if video.ambiguous or (video.tv and not video.single_episode):
        return video, False
    matches = []
    for archived, source in history:
        if archived.tv != video.tv or not _compatible(video, archived):
            continue
        if video.tv and not (archived.single_episode and archived.season is not None
                             and video.episode == archived.episode and video.season in (None, archived.season)):
            continue
        original_name = source.replace("\\", "/").rsplit("/", 1)[-1]
        same_file_name = video.name.casefold() == unicodedata.normalize("NFKC", original_name).casefold()
        exact_id = bool(video.tmdb_id and video.tmdb_id == archived.tmdb_id)
        same_year = bool(video.year and video.year == archived.year)
        if not (exact_id or (_same_title(video, archived) and (same_file_name or same_year))):
            continue
        # 仅归档过同名的裸集号不能证明季号，须有完全相同的来源文件名。
        if video.tv and video.season is None and not same_file_name:
            continue
        matches.append(archived)
    if (not matches or len({row.tmdb_id for row in matches if row.tmdb_id}) > 1
            or len({row.year for row in matches if row.year}) > 1 or len({row.season for row in matches}) > 1):
        return video, False
    return replace(video, season=matches[0].season if video.season is None else video.season), True


def _quality(name: str) -> tuple[int, str]:
    score, tags, _ = _tag_score(name)
    profile = infer_media_profile(name)
    return score, " · ".join(filter(None, (
        tags.get("resolution"), tags.get("media"), tags.get("effect"), tags.get("video_codec"),
        profile.bit_depth, profile.fps,
    )))


def _mark_archived_subtitles(files: list[tuple[dict, str]]) -> None:
    """仅确认同目录唯一视频的字幕归属，原始 stem 优先于语言尾缀。"""
    videos: dict[tuple[str, str], list[dict]] = defaultdict(list)
    subtitles = []
    for file, path in files:
        parent, _, name = path.rpartition("/")
        stem, dot, extension = name.rpartition(".")
        if not dot:
            continue
        extension = extension.lower()
        if extension in DEFAULT_VIDEO_EXTS:
            videos[parent, stem.casefold()].append(file)
        elif extension in SUBTITLE_EXTS and not file["locked"]:
            subtitles.append((file, parent, name, stem.casefold()))

    for file, parent, name, stem in subtitles:
        owners = videos.get((parent, stem)) or videos.get(
            (parent, SubtitleIdentity.parse(name).media_stem.casefold()), [],
        )
        if len(owners) == 1 and (index := owners[0].get("archived_video_index")) is not None:
            file["archived_video_index"] = index


def enrich_magnets(
    items: list[dict], *, owner: str = "", file_identities: dict[int, dict[int, tuple[str, int]]] | None = None,
) -> None:
    """原地补 display_title、episode_label、version_label、quality、group、recommended、in_library 和 year。

    group 是本批有效的可比较版本标识，空串表示独立候选。group_basis 为
    filename、hint 或空串，hint 表示建议同集。quality 是发布标签。
    in_library 表示该条资源的所有可识别视频均核实归档，False 也包含库存未知。
    archived_video_index 指向已核实的原视频索引，视频指向自身，专属字幕指向该视频。
    推荐只影响展示，文件级选择、锁定和提交权限由调用方保留。
    """
    if not items:
        return
    manifests = []
    file_identities = file_identities or {}
    for item in items:
        raw_title = safe_download_text(item["title"], limit=300, fallback="")
        dn = _parse(raw_title) if usable_download_title(raw_title) else _Release("")
        header, item["version_label"] = _hint_header(item["hint"])
        hint_text = "" if header else safe_download_text(item["hint"], limit=300, fallback="")
        hint = header or (_parse(hint_text) if usable_download_title(hint_text) else _Release(""))
        identities = file_identities.get(item["id"], {})
        files, videos = [], []
        for file in item["files"]:
            file.pop("archived_video_index", None)
            identity = identities.get(file["index"])
            path = (identity[0] if identity else file["name"]).replace("\\", "/")
            files.append((file, path))
            parent, _, name = path.rpartition("/")
            if (file["locked"] or name.rpartition(".")[2].lower() not in DEFAULT_VIDEO_EXTS
                    or is_sample_media_path(path)):
                continue
            videos.append((file, _fill_from_metadata(_parse(name, parent), dn, attached=True)))
        manifests.append((item, dn, hint, header, files, videos))

    history = _archive_history([release for *_, videos in manifests for _, release in videos])
    by_title: dict[tuple[str, int | None], list[tuple[_Release, str]]] = defaultdict(list)
    by_id: dict[tuple[str, int | None], list[tuple[_Release, str]]] = defaultdict(list)
    for archived, original in history:
        if archived.title:
            by_title[_comparison_key(archived.title), archived.episode].append((archived, original))
        if archived.tmdb_id:
            by_id[archived.tmdb_id, archived.episode].append((archived, original))
    try:
        preferences = owner_media_preferences(owner)
    except sqlite3.Error:
        preferences = default_media_preferences()

    versions = []
    hinted_positions = set()
    for item, dn, hint, header, files, videos in manifests:
        resolved = [
            _verified_archive(release, [
                *by_title.get((_comparison_key(release.title), release.episode), ()),
                *by_id.get((release.tmdb_id, release.episode), ()),
            ]) for _, release in videos
        ]
        releases = [_fill_from_metadata(release, hint, attached=False) for release, _ in resolved]
        lead = releases[0] if releases else dn
        same_title = bool(releases) and all(_same_title(lead, other) for other in releases)
        same_work = (same_title and not any(release.ambiguous for release in releases)
                     and len({release.year for release in releases if release.year}) <= 1
                     and len({release.tmdb_id for release in releases if release.tmdb_id}) <= 1)
        # 一个包中并存的多季、多集和未知编号都不会被代表文件折叠成同集版本。
        labels = list(dict.fromkeys(release.label for release in releases or [dn] if release.label))
        label = "、".join(labels[:4]) + (f"等 {len(labels)} 项" if len(labels) > 4 else "")
        qualities, scores = [], []
        archived_count = 0
        for (file, _), release, (_, present) in zip(videos, releases, resolved, strict=True):
            if present:
                file["archived_video_index"] = file["index"]
                archived_count += 1
            quality_score, quality = _quality(release.name)
            qualities.append(quality)
            if file["selected"] and not file["exclude_reason"]:
                preference = resource_preference_match(
                    {"title": release.name, "size_bytes": file["size"]}, preferences,
                    single_episode=release.single_episode,
                )
                scores.append(quality_score + preference["score"] if preference["eligible"] else None)
        if archived_count:
            _mark_archived_subtitles(files)
        in_library = bool(videos) and archived_count == len(videos)
        display_title = lead.title if same_title else dn.title if not any(release.title for release in releases) else ""
        quality_label = qualities[0] if qualities and len(set(qualities)) == 1 else ""
        item.update(
            display_title=safe_download_text(display_title, fallback="磁力任务"),
            episode_label=label,
            quality=quality_label if releases else _quality(dn.name)[1],
            group="", group_basis="", recommended=False, in_library=in_library,
            year=lead.year if same_work else dn.year if not releases else "",
        )
        score = min(scores) if (not item["disabled"] and same_work and scores
                                and all(candidate is not None for candidate in scores)) else None
        if same_work and len(releases) == 1 and lead.single_episode and lead.season is not None and lead.episode is not None:
            if resolved[0][0].season != lead.season:
                hinted_positions.add(item["id"])
            # 仅文件/同磁力发布名的原始季集可核对跨语言的说明，不能用说明自证。
            versions.append((item, lead, score, header if videos[0][1].season == lead.season else None))
        else:
            item["recommended"] = score is not None and not in_library

    suggested = _suggested_titles(versions)
    cohorts: dict[tuple[str, int | None, int | None], list[tuple[dict, _Release, int | None]]] = defaultdict(list)
    for item, release, score, _ in versions:
        title = suggested.get(item["id"], release.title)
        cohorts[_comparison_key(title), release.season, release.episode].append((item, release, score))

    for matches in cohorts.values():
        years = {release.year for _, release, _ in matches if release.year}
        identities = {release.tmdb_id for _, release, _ in matches if release.tmdb_id}
        compatible: dict[tuple[str, str], list[tuple[dict, int | None]]] = defaultdict(list)
        for item, release, score in matches:
            year = release.year if len(years) > 1 else ""
            identity = release.tmdb_id if len(identities) > 1 else ""
            if (len(years) > 1 and not year) or (len(identities) > 1 and not identity):
                continue
            compatible[year, identity].append((item, score))
        for candidates in compatible.values():
            present = any(item["in_library"] for item, _ in candidates)
            if len(candidates) > 1:
                group = f"episode-{min(item['id'] for item, _ in candidates)}"
                inferred = any(item["id"] in suggested or item["id"] in hinted_positions for item, _ in candidates)
                for item, _ in candidates:
                    item.update(group=group, group_basis="hint" if inferred else "filename")
                    if title := suggested.get(item["id"]):
                        item["display_title"] = safe_download_text(title, fallback="磁力任务")
            if not present:
                eligible = [(item, score) for item, score in candidates if score is not None]
                if eligible:
                    winner, _ = max(eligible, key=lambda row: (row[1], -row[0]["id"]))
                    winner["recommended"] = True
