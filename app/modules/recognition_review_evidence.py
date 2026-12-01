"""主动复核的证据投影；解析与编号证明仍复用整理器的领域实现。"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.modules.episode_mapping import infer_episode_mapping
from app.modules.media_identity import normalize_tmdb_id
from app.modules.recognition.resolver import _resolve_explicit_tmdb_marker
from app.modules.scraper import (
    MatchResult,
    TMDBScraper,
    _candidate_aliases,
    _low_information_query,
    extract_recognition_context,
    implicit_season_conflicts_with_candidate_title,
    parse_release_position,
    resolve_chapter_position,
    score_candidate,
)


def project_tmdb_season(detail: dict[str, Any], *, season: int) -> dict[str, Any]:
    """呈现有限的逐集资料，并显式保留缺失、脏数据和截断，不能伪装完整。"""
    raw = detail.get("episodes")
    valid = isinstance(raw, list) and bool(raw) and type(season) is int and 0 <= season <= 99
    declared_season = detail.get("season_number", season)
    valid = valid and type(declared_season) is int and declared_season == season
    rows: list[dict[str, Any]] = []
    numbers: set[int] = set()
    identifiers: set[int] = set()
    identity_complete = True
    truncated = isinstance(raw, list) and len(raw) > 500
    for item in raw[:500] if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            valid = False
            continue
        number = item.get("episode_number")
        item_season = item.get("season_number", season)
        if (type(number) is not int or number < 1 or number in numbers
                or type(item_season) is not int or item_season != season):
            valid = False
            continue
        numbers.add(number)
        identifier = item.get("id")
        if type(identifier) is not int or identifier <= 0:
            identity_complete = False
            identifier = None
        elif identifier in identifiers:
            valid = False
        else:
            identifiers.add(identifier)
        rows.append({
            "episode_number": number, "season_number": season, "id": identifier,
            "name": str(item.get("name") or "").strip()[:300],
            "air_date": str(item.get("air_date") or "").strip()[:16],
        })
    return {
        "found": bool(detail), "season": season,
        "name": str(detail.get("name") or "").strip()[:200],
        "episode_count": len(rows), "episode_numbers": sorted(numbers),
        "episodes": rows, "complete": valid and not truncated,
        "identity_complete": valid and not truncated and identity_complete,
        "truncated": truncated,
    }


def project_tmdb_detail(detail: dict[str, Any], *, media_type: str) -> dict[str, Any]:
    credits = detail.get("credits")
    credits = credits if isinstance(credits, dict) else {}
    cast = credits.get("cast")
    crew = credits.get("crew")
    aliases = _candidate_aliases(detail)
    runtime = detail.get("runtime")
    countries = detail.get("origin_country")
    if not isinstance(countries, list):
        countries = [item.get("iso_3166_1") for item in detail.get("production_countries") or []
                     if isinstance(item, dict)]
    return {
        "found": bool(detail), "id": str(detail.get("id") or ""),
        "media_type": media_type,
        "title": str(detail.get("name") or detail.get("title") or "").strip()[:300],
        "original_title": str(detail.get("original_name") or detail.get("original_title") or "").strip()[:300],
        "date": str(detail.get("first_air_date") or detail.get("release_date") or "").strip()[:16],
        "status": str(detail.get("status") or "").strip()[:80],
        "origin_country": [str(item)[:8] for item in countries[:8]],
        "genres": [str(item["name"])[:80] for item in list(detail.get("genres") or [])[:12]
                   if isinstance(item, dict) and item.get("name")],
        "number_of_seasons": detail.get("number_of_seasons"),
        "number_of_episodes": detail.get("number_of_episodes"),
        "overview": str(detail.get("overview") or "").strip()[:800],
        "aliases": [value[:300] for value in aliases[:20]],
        "aliases_truncated": len(aliases) > 20,
        "runtime": runtime if type(runtime) is int and runtime > 0 else None,
        "directors": [str(item.get("name") or "")[:150] for item in crew or []
                      if isinstance(item, dict) and item.get("job") == "Director"][:6],
        "cast": [{"name": str(item.get("name") or "")[:150],
                  "character": str(item.get("character") or "")[:150]}
                 for item in (cast[:10] if isinstance(cast, list) else []) if isinstance(item, dict)],
        "credits_available": isinstance(cast, list) or isinstance(crew, list),
    }


def _position(value: object, *, season: bool = False) -> int | None:
    if value is None or value == "":
        return None
    if type(value) is int or isinstance(value, str) and value.isdigit():
        number = int(value)
        if (0 if season else 1) <= number <= (99 if season else 9999):
            return number
    raise ValueError("invalid frozen position")


def source_candidate_evidence(
    scraper: TMDBScraper, payload: dict[str, Any], candidate: dict[str, Any], detail: dict[str, Any],
) -> dict[str, Any]:
    """逐文件重算来源身份及有效位置，不读取模型提供的映射或伪造人工确认。"""
    parent = str(payload.get("directory") or "")
    media_type = str(candidate.get("media_type") or "")
    tmdb_id = str(candidate.get("tmdb_id") or "")
    rows: list[dict[str, Any]] = []
    identity_reasons: list[str] = []
    position_reasons: list[str] = []
    matched = MatchResult(
        tmdb_id=tmdb_id, title=str(detail.get("name") or detail.get("title") or ""),
        year=str(detail.get("first_air_date") or detail.get("release_date") or "")[:4],
        media_type=media_type, provider="tmdb", external_id=tmdb_id, metadata=dict(detail),
    )
    for file in payload.get("files") or []:
        if not isinstance(file, dict) or not isinstance(file.get("name"), str):
            identity_reasons.append("source_file_invalid")
            continue
        name = file["name"]
        parsed = scraper.parse_media(name, parent)
        context = parsed.context
        source = {"season": parsed.source_season, "episode": parsed.source_episode}
        effective = {"season": parsed.effective_season, "episode": parsed.effective_episode}
        reason = "source_position"
        for key in ("season", "episode"):
            try:
                frozen = _position(file.get(key), season=key == "season")
            except ValueError:
                position_reasons.append("source_position_invalid")
                continue
            if source[key] is not None and frozen is not None and source[key] != frozen:
                position_reasons.append("source_position_conflict")
        marker_ids: set[str] = set()
        for value in (name, parent):
            marker, conflict = _resolve_explicit_tmdb_marker(value, nearest_first=True)
            if conflict:
                identity_reasons.append("source_tmdb_marker_conflict")
            if marker:
                marker_ids.add(normalize_tmdb_id(marker))
        if marker_ids and marker_ids != {tmdb_id}:
            identity_reasons.append("source_tmdb_marker_conflict")

        if media_type == "tv":
            if parse_release_position(name).get("episode_end") is not None:
                position_reasons.append("source_multi_episode_file")
            if implicit_season_conflicts_with_candidate_title(name, parent, matched, detail):
                position_reasons.append("source_position_conflict")
            overrides = any(rule.get("action") in {"season_override", "season_offset", "episode_offset"}
                            for rule in parsed.preprocess_rules)
            if overrides:
                reason = "recognition_preprocess"
            else:
                mapping = infer_episode_mapping(
                    source_season=effective["season"], source_episode=effective["episode"],
                    parent_path=parent, detail=detail, mode="auto",
                )
                confirmed = scraper.confirmed_numbering_mapping(context, tmdb_id, detail)
                if confirmed is not None:
                    mapping = confirmed
                if mapping.changed:
                    effective = {"season": mapping.target_season, "episode": mapping.target_episode}
                    reason = mapping.reason
                if effective["season"] is None and effective["episode"] is not None:
                    chapter, unresolved = resolve_chapter_position(
                        context, matched, detail, episode=effective["episode"],
                        source_episode=source["episode"], source_season=source["season"], tmdb_identity=True,
                    )
                    if chapter is not None:
                        effective = {"season": chapter.target_season, "episode": chapter.target_episode}
                        reason = chapter.reason
                    elif unresolved:
                        position_reasons.append("episode_position_incomplete")
            if effective["season"] is None or effective["episode"] is None:
                position_reasons.append("episode_position_incomplete")

        # 文件有独立片名时不允许用父目录中另一个作品盖过它；裸集号仍可用父目录。
        scoring_context = context
        independent = extract_recognition_context(name, "")
        if independent.filename_title and not _low_information_query(independent.filename_title):
            scoring_context = replace(independent, media_type=context.media_type, season=context.season, episode=context.episode)
        score = score_candidate(scoring_context, {**detail, "media_type": media_type})
        constraints = set(score.rejected_constraints)
        chapter_proven = reason in {"tmdb_season_title_evidence"} or reason.startswith("manual_confirmed_chapter:")
        if chapter_proven:
            constraints.discard("distinctive_title_tokens_missing")
        def title_key(value: object) -> str:
            return "".join(character.casefold() for character in str(value or "") if character.isalnum())
        chapter_title_verified = chapter_proven and any(
            value and not _low_information_query(str(value))
            and title_key(scoring_context.filename_title).startswith(title_key(value))
            for value in (detail.get("name"), detail.get("original_name"), *_candidate_aliases(detail))
        )
        if not any(value and not _low_information_query(value) for value in
                   (scoring_context.filename_title, scoring_context.folder_title)):
            identity_reasons.append("source_identity_unverified")
        elif constraints or not chapter_title_verified and max(score.title_score, score.original_title_score, score.alias_score) < 0.9:
            identity_reasons.append("source_title_mismatch")
        expected_year = context.filename_year or context.folder_year
        if expected_year and matched.year and expected_year != matched.year:
            season_years = {
                str(item.get("air_date") or "")[:4] for item in detail.get("seasons") or []
                if isinstance(item, dict) and item.get("season_number") == effective["season"]
            }
            if media_type != "tv" or expected_year not in season_years:
                identity_reasons.append("source_year_mismatch")
        rows.append({
            "name": name.replace("\\", "/").rsplit("/", 1)[-1][:500],
            "source_position": source, "effective_position": effective,
            "position_evidence": reason, "manual_position": False,
            "source_title": context.filename_title or context.folder_title,
        })
    if not rows:
        identity_reasons.append("source_file_missing")
    conflicting_identity = set(identity_reasons) - {"source_identity_unverified", "source_file_missing", "source_file_invalid"}
    return {
        "identity": "conflict" if conflicting_identity else "unresolved" if identity_reasons else "verified",
        "position": ("not_applicable" if media_type != "tv" else
                     "unresolved" if position_reasons else "pending"),
        "identity_reasons": sorted(set(identity_reasons)),
        "position_reasons": sorted(set(position_reasons)),
        "files": rows,
    }
