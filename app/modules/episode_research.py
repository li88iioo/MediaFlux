"""季集研究的确定性证据边界；模型不能提供任意源集到目标集的改写。"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import unicodedata
from collections import defaultdict
from datetime import date
from typing import Any

from app.clients.tmdb import TMDBClient, TMDBReadBudgetExceeded
from app.discovery.models import (
    ProviderAuthenticationError,
    ProviderInvalidResponse,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.discovery.providers.base import provider_http_status
from app.modules.recognition.extractors.guessit_adapter import _guessit_info
from app.modules.scraper import extract_recognition_context, parse_release_position
from app.sensitive_data import contains_sensitive_credential

POLICY_VERSION = 2
MAX_FILES = 80
MAX_CANDIDATES = 3
MAX_GROUPS = 6
MAX_GROUP_EPISODES = 1500
MAX_CATALOG_REQUESTS = 64
MAX_WEB_EVIDENCE = 4
_GROUP_ID = re.compile(r"[a-fA-F0-9]{24}\Z")
_NUMERIC_ID = re.compile(r"[0-9]{1,12}\Z")


class EpisodeResearchError(ValueError):
    def __init__(self, code: str, message: str = "季集研究缺少可核验证据", *, retry_after_seconds: int = 0):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = min(86400, max(0, retry_after_seconds)) if type(retry_after_seconds) is int else 0


def _integer(value: object, *, minimum: int = 0, maximum: int = 9999) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise EpisodeResearchError("invalid_integer", "元数据中的编号必须是有效整数")
    return value


def _identity(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise EpisodeResearchError("invalid_identity")
    text = str(value).strip()
    if not _NUMERIC_ID.fullmatch(text) or int(text) <= 0:
        raise EpisodeResearchError("invalid_identity")
    return str(int(text))


def _text(value: object, *, limit: int = 300) -> str:
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise EpisodeResearchError("invalid_text")
    text = value.strip()
    if contains_sensitive_credential(text):
        raise EpisodeResearchError("unsafe_input", "研究材料疑似包含凭据，已保留人工确认")
    return text


def _title_key(value: str) -> str:
    return "".join(c.casefold() for c in unicodedata.normalize("NFKC", value) if c.isalnum())


def _episode_title_key(value: str) -> str:
    """单集题名必须有区分力，通用集号/特典标签不能证明一集的身份。"""
    key = _title_key(value)
    if len(key) < 4 or key in {"pilot", "episode", "episodes", "special", "specials", "特别篇", "特別篇", "总集篇", "總集篇"}:
        return ""
    number = r"[0-9零〇一二两兩三四五六七八九十百千万萬]+"
    if re.fullmatch(rf"(?:episode|ep|special|part|chapter|ova|oad|第)?{number}(?:集|话|話|回|部|篇)?", key):
        return ""
    words = r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|and)+"
    if re.fullmatch(rf"(?:episode|ep|special|part|chapter|ova|oad)(?:[ivxlcdm]+|{words})", key):
        return ""
    return key


def _source_episode_evidence(name: str, season: int, episode: int) -> dict[str, str]:
    """只从冻结文件名取单集线索；不接收调用方或模型补填的名称/日期。"""
    guessed = _guessit_info(name)
    if type(guessed.get("season")) is not int or type(guessed.get("episode")) is not int:
        return {}
    if (guessed["season"], guessed["episode"]) != (season, episode):
        return {}
    title = guessed.get("episode_title")
    if not isinstance(title, str) or len(title) > 300 or not _episode_title_key(title):
        return {}
    result = {"episode_title": _text(title, limit=300)}
    aired_on = guessed.get("date")
    if type(aired_on) is date:
        result["air_date"] = aired_on.isoformat()
    return result


def _air_date_text(value: object) -> str:
    if value in (None, ""):
        return ""
    text = _text(value, limit=10)
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise EpisodeResearchError("invalid_episode_date") from exc


def _source_title(value: str, *, context_title: bool = False) -> str:
    context = extract_recognition_context(value)
    title = _text(context.filename_title or context.normalized_title or "", limit=500)
    key = _title_key(title)
    if not key:
        return ""
    # “诛仙”“V”等短标题仍是身份约束，不能被目录覆盖；24.S01E11 中的
    # 24也可能是真实作品名。仅真正无作品前缀的纯集号文件允许上下文兜底。
    if (not context_title and re.fullmatch(r"(?:episode|ep|e)?[0-9]+", key)
            and not re.search(r"(?i)S[0-9]{1,2}E[0-9]{1,4}", value)):
        return ""
    return title


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def normalize_case(payload: dict[str, Any], *, coverage_payload: dict | None = None,
                   coverage_start: int = 0) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise EpisodeResearchError("invalid_case")
    raw_files = payload.get("files")
    raw_candidates = payload.get("candidates")
    if not isinstance(raw_files, list) or not 1 <= len(raw_files) <= MAX_FILES:
        raise EpisodeResearchError("case_file_limit")
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raise EpisodeResearchError("no_candidate")
    candidates = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_candidates[:MAX_CANDIDATES]):
        if not isinstance(item, dict):
            raise EpisodeResearchError("invalid_candidate")
        if item.get("media_type") != "tv" or str(item.get("provider") or "tmdb").lower() != "tmdb":
            continue
        identity = _identity(item.get("tmdb_id"))
        if identity in seen_ids:
            raise EpisodeResearchError("duplicate_candidate")
        seen_ids.add(identity)
        title = _text(item.get("title") or "", limit=300)
        if not title:
            raise EpisodeResearchError("candidate_title_missing")
        year = _text(str(item.get("year") or ""), limit=4)
        if year and not re.fullmatch(r"[0-9]{4}", year):
            raise EpisodeResearchError("invalid_candidate_year")
        candidates.append({"index": index, "tmdb_id": identity, "title": title, "year": year, "media_type": "tv"})
    if not candidates:
        raise EpisodeResearchError("no_tv_candidate")
    files = []
    positions: set[tuple[int, int]] = set()
    for index, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise EpisodeResearchError("invalid_file")
        raw_name = _text(item.get("name") or "", limit=1000)
        name = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
        if not name:
            raise EpisodeResearchError("source_name_missing")
        parsed = parse_release_position(name, file_context=True)
        if parsed.get("episode_end") is not None:
            raise EpisodeResearchError("multi_episode_file", "多集合并文件不能自动逐集重命名")
        season = parsed.get("season") if parsed.get("season") is not None else item.get("season")
        episode = parsed.get("episode") if parsed.get("episode") is not None else item.get("episode")
        if season is None or episode is None:
            raise EpisodeResearchError("source_position_incomplete")
        season = _integer(season, maximum=99)
        episode = _integer(episode, minimum=1)
        if (season, episode) in positions:
            raise EpisodeResearchError("duplicate_source_position")
        positions.add((season, episode))
        size = item.get("size", 0)
        if size is None:
            size = 0
        size = _integer(size, maximum=2**63-1)
        files.append({"index": index, "name": name, "source_season": season, "source_episode": episode,
                      "size": size, "source_title": _source_title(name),
                      "episode_evidence": _source_episode_evidence(name, season, episode)})
    context_titles = []
    for value in (payload.get("identity"), str(payload.get("directory") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]):
        if isinstance(value, str) and value.strip():
            title = _source_title(_text(value, limit=500), context_title=True)
            if title:
                context_titles.append(title)
    normalized: dict[str, Any] = {"files": files, "candidates": candidates, "context_titles": context_titles, "version": POLICY_VERSION}
    if coverage_payload is not None:
        from app.modules.recognition_review_cases import case_fingerprint
        from app.repositories.organize_confirmations import MAX_REVIEW_CASE_FILES
        coverage = coverage_payload.get("files")
        if (not isinstance(coverage, list) or not MAX_FILES < len(coverage) <= MAX_REVIEW_CASE_FILES
                or type(coverage_start) is not int or coverage_start < 0
                or coverage[coverage_start:coverage_start + len(raw_files)] != raw_files
                or case_fingerprint({**payload, "files": coverage}) != case_fingerprint(coverage_payload)):
            raise EpisodeResearchError("research_case_changed")
        complete_files = []
        complete_positions = set()
        for offset in range(0, len(coverage), MAX_FILES):
            window = normalize_case({**coverage_payload, "files": coverage[offset:offset + MAX_FILES]})
            for row in window["files"]:
                position = (row["source_season"], row["source_episode"])
                if position in complete_positions:
                    raise EpisodeResearchError("duplicate_source_position")
                complete_positions.add(position)
                complete_files.append({**row, "index": row["index"] + offset})
        normalized.update(coverage_files=complete_files, coverage_start=coverage_start,
                     coverage_fingerprint=case_fingerprint(coverage_payload))
    return {**normalized, "case_key": _digest(normalized)}


def _candidate(case: dict, index: int) -> dict:
    _integer(index, maximum=MAX_CANDIDATES-1)
    for item in case["candidates"]:
        if item["index"] == index:
            return item
    raise EpisodeResearchError("candidate_not_frozen")


def _group_positions(data: dict) -> dict[int, list[dict]]:
    groups = data.get("groups")
    if not isinstance(groups, list) or not 1 <= len(groups) <= 100:
        raise EpisodeResearchError("invalid_group_data")
    positions: dict[int, list[dict]] = {}
    total = 0
    for group in groups:
        if not isinstance(group, dict):
            raise EpisodeResearchError("invalid_group_data")
        season = _integer(group.get("order"), maximum=99)
        if season in positions:
            raise EpisodeResearchError("duplicate_group_order")
        rows = group.get("episodes")
        if not isinstance(rows, list) or not rows:
            raise EpisodeResearchError("invalid_group_data")
        total += len(rows)
        if total > MAX_GROUP_EPISODES:
            raise EpisodeResearchError("group_episode_limit")
        clean = []
        seen_ids: set[str] = set()
        seen_targets: set[tuple[int, int]] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise EpisodeResearchError("invalid_group_data")
            identity = _identity(row.get("id"))
            order = _integer(row.get("order"), maximum=MAX_GROUP_EPISODES)
            target_season = _integer(row.get("season_number"), maximum=99)
            target_episode = _integer(row.get("episode_number"), minimum=1)
            if identity in seen_ids or (target_season, target_episode) in seen_targets:
                raise EpisodeResearchError("duplicate_group_episode")
            seen_ids.add(identity)
            seen_targets.add((target_season, target_episode))
            clean.append({"order": order, "target_season": target_season, "target_episode": target_episode,
                          "episode_id": int(identity), "name": _text(row.get("name") or "", limit=300),
                          "air_date": _air_date_text(row.get("air_date"))})
        clean.sort(key=lambda x: x["order"])
        if [x["order"] for x in clean] != list(range(len(clean))):
            raise EpisodeResearchError("non_contiguous_group_order")
        positions[season] = clean
    return positions


def _map_group(case: dict, data: dict, *, require_complete: bool = True) -> list[dict] | None:
    groups = _group_positions(data)
    by_season: dict[int, list[int]] = defaultdict(list)
    for item in case.get("coverage_files", case["files"]):
        by_season[item["source_season"]].append(item["source_episode"])
    for season, numbers in by_season.items():
        rows = groups.get(season)
        if not rows:
            return None
        numbers.sort()
        if numbers[0] < 1 or numbers[-1] > len(rows):
            return None
        if require_complete:
            if numbers != list(range(numbers[0], numbers[-1]+1)):
                return None
            # 无额外单集身份线索时，仍只接受完整包或完整尾包。
            if numbers[-1] != len(rows) or (numbers[0] > 1 and len(numbers) < 3):
                return None
    mappings = []
    targets: set[tuple[int, int]] = set()
    for item in case["files"]:
        row = groups[item["source_season"]][item["source_episode"]-1]
        target = (row["target_season"], row["target_episode"])
        if target in targets:
            raise EpisodeResearchError("duplicate_target_position")
        targets.add(target)
        mappings.append({"file_index": item["index"], "source_season": item["source_season"],
                         "source_episode": item["source_episode"], "target_season": target[0],
                         "target_episode": target[1], "episode_id": row["episode_id"]})
    return mappings


class EpisodeEvidenceReader:
    """固定 TMDB 路径、有限请求、独立生命周期的服务端证据读取器。"""
    def __init__(self, case: dict, *, client=None, max_requests: int | None = None, timeout_seconds: float = 90):
        self.case = copy.deepcopy(case)
        self.client = client if client is not None else TMDBClient(timeout=10, retries=0)
        self._owns_client = client is None
        self._deadline = time.monotonic() + min(120, max(0.001, timeout_seconds))
        self._default_request_budget = max_requests is None
        self._max_requests = _integer(16 if max_requests is None else max_requests, minimum=1, maximum=24)
        self._catalog_request_ceiling = self._max_requests
        self._requests = 0
        self._closed = False
        self._resources_closed = False
        self._responses: dict[str, dict] = {}
        self._response_snapshot: dict[str, dict] | None = None
        self._listed: dict[int, list[dict]] = {}
        self._details: dict[int, dict] = {}

    @property
    def request_count(self) -> int:
        return self._requests

    def close(self) -> bool:
        self._closed = True
        if self._resources_closed:
            return True
        if self._owns_client and self.client.close() is False:
            return False
        self._resources_closed = True
        return True

    def limit_deadline(self, deadline_at: float) -> None:
        self._deadline = min(self._deadline, float(deadline_at))
        self._check()

    def allow_catalog_expansion(self, maximum: int = MAX_CATALOG_REQUESTS) -> None:
        """默认16次的宿主案例可按真实季目录扩展；显式小预算仍严格执行。"""
        if self._default_request_budget:
            self._catalog_request_ceiling = _integer(maximum, minimum=16, maximum=MAX_CATALOG_REQUESTS)
        self._check()

    def use_response_snapshot(self, snapshot: dict[str, dict]) -> None:
        """宿主的一次整组 fresh 重验可共享响应；不接受模型提供或持久旧缓存。"""
        self._check()
        self._response_snapshot = snapshot

    def _check(self) -> None:
        if self._closed:
            raise EpisodeResearchError("reader_closed")
        if time.monotonic() >= self._deadline:
            raise EpisodeResearchError("research_timeout")

    def _get(self, path: str) -> dict:
        self._check()
        if path in self._responses:
            return copy.deepcopy(self._responses[path])
        if self._response_snapshot is not None and path in self._response_snapshot:
            self._responses[path] = copy.deepcopy(self._response_snapshot[path])
            return copy.deepcopy(self._responses[path])
        if self._requests >= self._max_requests:
            raise EpisodeResearchError("tmdb_request_budget")
        self._requests += 1
        try:
            data = self.client.get(path, deadline_at=self._deadline, retries=0)
        except TMDBReadBudgetExceeded as exc:
            raise EpisodeResearchError("research_timeout" if str(exc) == "deadline" else "tmdb_request_budget") from exc
        except ProviderNotConfigured as exc:
            raise EpisodeResearchError("tmdb_not_configured", "TMDB 证据服务尚未配置") from exc
        except ProviderAuthenticationError as exc:
            raise EpisodeResearchError("tmdb_authentication", "TMDB 证据服务认证失败") from exc
        except ProviderInvalidResponse as exc:
            raise EpisodeResearchError("tmdb_invalid_response", "TMDB 证据响应无效") from exc
        except (ProviderTimeout, ProviderRateLimited, ProviderUnavailable) as exc:
            upstream_status = provider_http_status(exc)
            if (not isinstance(exc, ProviderRateLimited) and isinstance(exc, ProviderUnavailable)
                    and upstream_status is not None and 400 <= upstream_status < 500 and upstream_status != 429):
                raise EpisodeResearchError("tmdb_evidence_missing", "TMDB 暂无所需证据条目") from exc
            raise EpisodeResearchError("tmdb_unavailable", "TMDB 证据读取暂不可用",
                                       retry_after_seconds=getattr(exc, "retry_after", 0)) from exc
        except Exception as exc:
            raise EpisodeResearchError("tmdb_read_failed", "TMDB 证据读取失败") from exc
        self._check()
        if not isinstance(data, dict) or not data:
            raise EpisodeResearchError("tmdb_invalid_response")
        try:
            if len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) > 2*1024*1024:
                raise EpisodeResearchError("tmdb_response_limit")
        except (TypeError, ValueError) as exc:
            if isinstance(exc, EpisodeResearchError):
                raise
            raise EpisodeResearchError("tmdb_invalid_response") from exc
        self._responses[path] = copy.deepcopy(data)
        if self._response_snapshot is not None:
            if path not in self._response_snapshot and len(self._response_snapshot) >= MAX_CATALOG_REQUESTS:
                raise EpisodeResearchError("tmdb_request_budget")
            self._response_snapshot[path] = copy.deepcopy(data)
        return data

    def inspect_candidate(self, index: int) -> dict:
        item = _candidate(self.case, index)
        data = self._get(f"/tv/{item['tmdb_id']}")
        if _identity(data.get("id")) != item["tmdb_id"]:
            raise EpisodeResearchError("candidate_identity_mismatch")
        title = _text(data.get("name") or data.get("original_name") or "")
        if not title:
            raise EpisodeResearchError("candidate_title_missing")
        # 冻结候选不能用别的年份/同名翻拍悄悄替换；空年份不当作强证据。
        year = str(data.get("first_air_date") or "")[:4]
        if item["year"] and year and item["year"] != year:
            raise EpisodeResearchError("candidate_year_mismatch")
        aliases = {_title_key(title), _title_key(_text(data.get("original_name") or ""))} - {""}
        candidate_title = _title_key(item["title"])
        source_titles = [_title_key(row["source_title"]) for row in self.case["files"] if row.get("source_title")]
        context_titles = {_title_key(value) for value in self.case.get("context_titles", [])}
        if candidate_title not in aliases or any(value not in aliases for value in source_titles) or (not source_titles and not aliases.intersection(context_titles)):
            alternatives = self._get(f"/tv/{item['tmdb_id']}/alternative_titles")
            if _identity(alternatives.get("id")) != item["tmdb_id"] or not isinstance(alternatives.get("results"), list):
                raise EpisodeResearchError("candidate_alias_invalid")
            for row in alternatives["results"][:100]:
                if isinstance(row, dict):
                    aliases.add(_title_key(_text(row.get("title") or "")))
        if candidate_title not in aliases:
            raise EpisodeResearchError("candidate_title_mismatch")
        if any(value not in aliases for value in source_titles) or (not source_titles and not aliases.intersection(context_titles)):
            raise EpisodeResearchError("source_identity_unproven", "原发布名与候选作品缺少一致的官方标题/别名证据")
        self._details[index] = data
        return {"candidate_index": index, "tmdb_id": item["tmdb_id"], "title": title,
                "original_title": _text(data.get("original_name") or ""), "year": year,
                "seasons": [{"season_number": row.get("season_number"), "episode_count": row.get("episode_count")}
                            for row in list(data.get("seasons") or [])[:100] if isinstance(row, dict)]}

    def list_groups(self, index: int) -> dict:
        item = _candidate(self.case, index)
        if index not in self._details:
            self.inspect_candidate(index)
        data = self._get(f"/tv/{item['tmdb_id']}/episode_groups")
        if _identity(data.get("id")) != item["tmdb_id"]:
            raise EpisodeResearchError("group_candidate_mismatch")
        rows = data.get("results")
        if not isinstance(rows, list) or len(rows) > MAX_GROUPS:
            raise EpisodeResearchError("episode_group_limit")
        groups = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise EpisodeResearchError("invalid_group_index")
            group_id = row.get("id")
            if not isinstance(group_id, str) or not _GROUP_ID.fullmatch(group_id) or group_id in seen:
                raise EpisodeResearchError("invalid_group_identity")
            seen.add(group_id)
            groups.append({"id": group_id, "name": _text(row.get("name") or "", limit=200),
                           "group_count": _integer(row.get("group_count"), minimum=1, maximum=100),
                           "episode_count": _integer(row.get("episode_count"), minimum=1, maximum=MAX_GROUP_EPISODES)})
        self._listed[index] = groups
        return {"candidate_index": index, "tmdb_id": item["tmdb_id"], "groups": copy.deepcopy(groups)}

    def _load_group(self, index: int, group_id: str) -> dict:
        self._check()
        rows = self._listed.get(index)
        if rows is None:
            raise EpisodeResearchError("group_index_not_read")
        listed = next((row for row in rows if row["id"] == group_id), None)
        if listed is None:
            raise EpisodeResearchError("group_not_listed")
        data = self._get(f"/tv/episode_group/{group_id}")
        if data.get("id") != group_id:
            raise EpisodeResearchError("group_identity_mismatch")
        positions = _group_positions(data)
        if len(positions) != listed["group_count"] or sum(len(rows) for rows in positions.values()) != listed["episode_count"]:
            raise EpisodeResearchError("group_index_changed")
        return data

    def read_group(self, index: int, group_id: str) -> dict:
        _candidate(self.case, index)
        data = self._load_group(index, group_id)
        positions = _group_positions(data)
        source_seasons = {row["source_season"] for row in self.case["files"]}
        return {"candidate_index": index, "group_id": group_id, "name": _text(data.get("name") or "", limit=200),
                "requires_episode_evidence": _map_group(self.case, data) is None,
                "groups": [{"source_season": season, "episode_count": len(rows),
                            "episodes": [{"source_episode": row["order"]+1, **{key: row[key] for key in ("target_season", "target_episode", "episode_id", "name", "air_date")}}
                                         for row in rows if any(f["source_season"] == season and f["source_episode"] == row["order"]+1 for f in self.case["files"])]}
                           for season, rows in positions.items() if season in source_seasons]}

    def _season_rows(self, index: int, season: int, *, allow_empty: bool = False) -> dict[int, dict]:
        item = _candidate(self.case, index)
        details = self._get(f"/tv/{item['tmdb_id']}/season/{season}")
        if _integer(details.get("season_number"), maximum=99) != season:
            raise EpisodeResearchError("target_season_mismatch")
        rows = details.get("episodes")
        if not isinstance(rows, list) or not (0 if allow_empty else 1) <= len(rows) <= MAX_GROUP_EPISODES:
            raise EpisodeResearchError("target_season_invalid")
        episodes: dict[int, dict] = {}
        seen_ids: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise EpisodeResearchError("target_episode_invalid")
            number = _integer(row.get("episode_number"), minimum=1)
            identity = int(_identity(row.get("id")))
            if row.get("show_id") is not None and str(row["show_id"]) != str(item["tmdb_id"]):
                raise EpisodeResearchError("target_episode_identity_changed")
            if _integer(row.get("season_number", season), maximum=99) != season or number in episodes or identity in seen_ids:
                raise EpisodeResearchError("target_episode_ambiguous")
            episodes[number] = {"episode_id": identity, "name": _text(row.get("name") or "", limit=300),
                                "air_date": _air_date_text(row.get("air_date"))}
            seen_ids.add(identity)
        return episodes

    def _season_episodes(self, index: int, season: int) -> dict[int, int]:
        return {number: row["episode_id"] for number, row in self._season_rows(index, season).items()}

    def _complete_series_episodes(self, index: int) -> dict[int, dict[int, dict]]:
        """单集题名排歧需要整部作品，不能把某个group的局部目录当全集。"""
        declared = self._details[index].get("seasons")
        if not isinstance(declared, list) or not declared:
            raise EpisodeResearchError("episode_title_evidence_incomplete")
        counts: dict[int, int] = {}
        for row in declared:
            if not isinstance(row, dict):
                raise EpisodeResearchError("standard_season_index_invalid")
            season = _integer(row.get("season_number"), maximum=99)
            if season in counts:
                raise EpisodeResearchError("standard_season_index_invalid")
            count = row.get("episode_count")
            if type(count) is not int or not 0 <= count <= MAX_GROUP_EPISODES:
                raise EpisodeResearchError("episode_title_evidence_incomplete")
            counts[season] = count
        if sum(counts.values()) > MAX_GROUP_EPISODES:
            raise EpisodeResearchError("series_episode_limit")
        item = _candidate(self.case, index)
        available = set(self._responses) | set(self._response_snapshot or {})
        missing_reads = sum(f"/tv/{item['tmdb_id']}/season/{season}" not in available for season in counts)
        required = self._requests + missing_reads
        if required > self._catalog_request_ceiling:
            raise EpisodeResearchError("tmdb_request_budget", "完整季目录超过本轮有界证据查询额度")
        self._max_requests = max(self._max_requests, required)
        live: dict[int, dict[int, dict]] = {}
        seen_ids: set[int] = set()
        for season, count in sorted(counts.items()):
            episodes = self._season_rows(index, season, allow_empty=True)
            if len(episodes) != count:
                raise EpisodeResearchError("episode_title_evidence_incomplete", "实际季条目与声明数量不一致，无法证明题名唯一")
            for row in episodes.values():
                if not row["name"]:
                    raise EpisodeResearchError("episode_title_evidence_incomplete", "单集题名缺失，无法证明题名唯一")
                if row["episode_id"] in seen_ids:
                    raise EpisodeResearchError("target_episode_ambiguous")
                seen_ids.add(row["episode_id"])
            live[season] = episodes
        return live

    def _named_subset_matches(self, index: int, mapping: list[dict], data: dict) -> bool:
        """用真实单集题名证明子集；缺失元数据不能被当作排除竞争解释的证据。"""
        source_evidence = [row.get("episode_evidence") or {} for row in self.case["files"]]
        if any(not _episode_title_key(row.get("episode_title", "")) for row in source_evidence):
            return False
        positions = _group_positions(data)
        live = self._complete_series_episodes(index)
        episodes = {(season, number, row["episode_id"]): row
                    for season, rows in live.items() for number, row in rows.items()}
        for rows in positions.values():
            for row in rows:
                target = live.get(row["target_season"], {}).get(row["target_episode"])
                if target is None or target["episode_id"] != row["episode_id"]:
                    raise EpisodeResearchError("target_episode_identity_changed")
        for row in mapping:
            source = source_evidence[row["file_index"]]
            key = _episode_title_key(source["episode_title"])
            matches = {target for target, detail in episodes.items()
                       if _episode_title_key(detail["name"]) == key}
            if source.get("air_date"):
                # 空日期不能用于排除同名条目，否则缺资料反而会降低通过门槛。
                if any(not episodes[target]["air_date"] for target in matches):
                    raise EpisodeResearchError("episode_date_evidence_incomplete")
                matches = {target for target in matches if episodes[target]["air_date"] == source["air_date"]}
            if len(matches) > 1:
                raise EpisodeResearchError("ambiguous_episode_titles", "同名单集仍对应多个目标条目，需补充证据")
            expected = (row["target_season"], row["target_episode"], row["episode_id"])
            if matches != {expected}:
                return False
        return True

    def validate(self, index: int, group_id: str, *, web_evidence=()) -> dict:
        self._check()
        item = _candidate(self.case, index)
        if index not in self._details or index not in self._listed:
            raise EpisodeResearchError("evidence_not_read")
        data = self._load_group(index, group_id)
        mapping = _map_group(self.case, data)
        proof_kind = "complete_release"
        if not mapping:
            mapping = _map_group(self.case, data, require_complete=False)
            if not mapping or not self._named_subset_matches(index, mapping, data):
                raise EpisodeResearchError("release_order_not_proven", "不完整发布包缺少与实际目标条目一致的唯一单集题名")
            proof_kind = "episode_titles"
        for other in self._listed[index]:
            if other["id"] == group_id:
                continue
            competing_data = self._load_group(index, other["id"])
            competing = _map_group(self.case, competing_data, require_complete=proof_kind == "complete_release")
            if competing is not None and proof_kind == "episode_titles" and not self._named_subset_matches(index, competing, competing_data):
                competing = None
            if competing is not None and competing != mapping:
                raise EpisodeResearchError("ambiguous_episode_groups", "存在多个相互冲突的发布顺序，需人工确认")
        # 标准季集也是竞争解释，即使TMDB没有把它重复登记成episode group。
        # 对已存在的SxxExx改成另一个ID/位置，不能因“只有一个DVD组”就自动通过。
        declared = self._details[index].get("seasons")
        if not isinstance(declared, list):
            raise EpisodeResearchError("standard_season_index_missing")
        declared_seasons: set[int] = set()
        for row in declared:
            if not isinstance(row, dict):
                raise EpisodeResearchError("standard_season_index_invalid")
            season = _integer(row.get("season_number"), maximum=99)
            if season in declared_seasons:
                raise EpisodeResearchError("standard_season_index_invalid")
            declared_seasons.add(season)
        seasons: dict[int, dict[int, int]] = {}
        for season in sorted({row["source_season"] for row in mapping} & declared_seasons):
            seasons[season] = self._season_episodes(index, season)
        for row in mapping:
            standard_id = seasons.get(row["source_season"], {}).get(row["source_episode"])
            if standard_id is not None and (row["source_season"], row["source_episode"], standard_id) != (row["target_season"], row["target_episode"], row["episode_id"]):
                raise EpisodeResearchError("standard_order_conflict", "标准季集仍是有效解释，不能自动采用不同的替代顺序")
        for season in sorted({row["target_season"] for row in mapping} - seasons.keys()):
            seasons[season] = self._season_episodes(index, season)
        for row in mapping:
            if seasons[row["target_season"]].get(row["target_episode"]) != row["episode_id"]:
                raise EpisodeResearchError("target_episode_identity_changed")
        evidence = [{"provider": "tmdb", "url": "https://api.themoviedb.org/3"+path, "sha256": _digest(value)}
                    for path, value in sorted(self._responses.items())]
        for row in list(web_evidence)[:MAX_WEB_EVIDENCE]:
            if (isinstance(row, dict) and isinstance(row.get("url"), str) and row["url"].startswith("https://")
                    and isinstance(row.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
                    and not contains_sensitive_credential(row["url"])):
                evidence.append({"provider": "web", "url": row["url"][:2000], "sha256": row["sha256"]})
        return {"version": POLICY_VERSION, "status": "verified", "reason_code": "episode_group_proven",
                "case_key": self.case["case_key"], "candidate_index": index, "tmdb_id": item["tmdb_id"],
                "group_id": group_id, "group_fingerprint": _digest(_group_positions(data)), "mappings": mapping,
                "proof_kind": proof_kind, "evidence": evidence}
