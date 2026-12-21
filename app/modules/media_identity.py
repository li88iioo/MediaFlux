"""跨入口共享的媒体身份键与季集标量规范化。"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

_TMDB_ID_RE = re.compile(r"[0-9]{1,10}")
_EPISODE_LABEL_RE = re.compile(r"(?i)^(?:S(?P<season>[0-9]{1,3}))?E(?P<episode>[0-9]{1,4})$")


def normalize_tmdb_id(value: object) -> str:
    """规范数字 TMDB ID；拒绝模糊值和零。"""
    raw = str(value or "").strip()
    if not _TMDB_ID_RE.fullmatch(raw):
        raise ValueError("TMDB ID 必须是 1 至 10 位数字")
    normalized = str(int(raw))
    if normalized == "0":
        raise ValueError("TMDB ID 不能为 0")
    return normalized


def validate_tmdb_season_rows(payload: Mapping[str, Any], identity: str, season: int) -> tuple[list[dict], bool]:
    """逐项验证实际季集号和已知单集 ID。允许跳号、乱序和未提供 ID 的条目。"""
    rows = payload.get("episodes")
    if (type(payload.get("season_number")) is not int or payload["season_number"] != season
            or not isinstance(rows, list)):
        raise ValueError("TMDB 季详情缺少完整 episodes 列表或季号不符")
    numbers: set[int] = set()
    identifiers: set[int] = set()
    for item in rows:
        if (not isinstance(item, dict) or type(item.get("episode_number")) is not int
                or item["episode_number"] < 1 or type(item.get("season_number")) is not int
                or item["season_number"] != season or item["episode_number"] in numbers):
            raise ValueError("TMDB 季详情含无效、重复集号或错误季号，未返回不完整列表")
        numbers.add(item["episode_number"])
        if item.get("show_id") is not None and str(item["show_id"]) != identity:
            raise ValueError("TMDB 单集所属剧集与请求不符")
        episode_id = item.get("id")
        if episode_id is None:
            continue
        if type(episode_id) is not int or episode_id <= 0 or episode_id in identifiers:
            raise ValueError("TMDB 季详情含无效或重复的单集 ID")
        identifiers.add(episode_id)
    return rows, bool(rows) and len(identifiers) == len(rows)


def valid_season_evidence(arguments: dict, result: Mapping[str, Any]) -> bool:
    """按本次查询复核宿主季表。普通字段验收允许未知 ID，完整身份由单独的声明条件核验。"""
    season = arguments.get("season")
    if (type(season) is not int or not 0 <= season <= 100 or result.get("provider") != "tmdb"
            or result.get("media_type") != "tv" or result.get("source_complete") is not True):
        return False
    try:
        identity = normalize_tmdb_id(arguments.get("tmdb_id"))
        rows, complete = validate_tmdb_season_rows(result, identity, season)
    except ValueError:
        return False
    return (result.get("tmdb_id") == identity and type(result.get("total")) is int
            and result["total"] == len(rows) and result.get("identity_complete", complete) is complete)


def build_media_key(
    tmdb_id: object,
    media_type: str,
    season: int | None = None,
    episode: int | None = None,
) -> str:
    """构造可供 RSS 与媒体订阅共同使用的 canonical key。"""
    normalized_id = normalize_tmdb_id(tmdb_id)
    normalized_type = (media_type or "").strip().lower()
    if normalized_type == "movie":
        return f"tmdb:{normalized_id}:movie"
    if normalized_type != "tv" or season is None or episode is None:
        raise ValueError("剧集媒体键缺少季集号")
    normalized_season = season
    normalized_episode = episode
    if not 0 <= normalized_season <= 100 or not 1 <= normalized_episode <= 9999:
        raise ValueError("剧集季集号超出支持范围")
    return f"tmdb:{normalized_id}:tv:S{normalized_season:02d}E{normalized_episode:03d}"


def parse_episode_label(value: object, *, default_season: int = 1) -> tuple[int, int] | None:
    """只解析结构化 SxxEyy / Exx 标签，不以标题相似度猜测媒体身份。"""
    raw = str(value or "").strip()
    match = _EPISODE_LABEL_RE.fullmatch(raw)
    if not match:
        return None
    season = int(match.group("season")) if match.group("season") is not None else default_season
    episode = int(match.group("episode"))
    if not 0 <= season <= 100 or not 1 <= episode <= 9999:
        return None
    return season, episode


def normalize_media_number(value: Any) -> int | None:
    """把外部解析器的季集值收敛为 SQLite 可绑定标量。"""
    candidates = value if isinstance(value, (list, tuple, set)) else (value,)
    for candidate in candidates:
        if candidate in (None, "") or isinstance(candidate, bool):
            continue
        try:
            number = int(float(candidate))
        except (TypeError, ValueError, OverflowError):
            continue
        if number >= 0:
            return number
    return None


def confirmed_manual_position(release_parse: object) -> dict | None:
    """读取已确认的季集覆盖；预览与持久学习使用同一份格式约束。"""
    if not isinstance(release_parse, dict):
        return None
    position = release_parse.get("manual_position")
    if not isinstance(position, dict) or position.get("source") != "manual_correction" or type(position.get("version")) is not int or position["version"] != 1:
        return None
    season, episode = position.get("season"), position.get("episode")
    if type(season) is not int or not 0 <= season <= 999:
        return None
    if episode is not None and (type(episode) is not int or not 1 <= episode <= 999):
        return None
    return dict(position)


def tmdb_alias_values(candidate: dict) -> list[object]:
    """共享 TMDB 别名/翻译遍历；调用方保留各自的去重和标题比较语义。"""
    values: list[object] = []
    for key in ("aliases", "alternative_titles", "translations"):
        collection = candidate.get(key) or []
        if isinstance(collection, dict):
            collection = (
                collection.get("titles")
                or collection.get("results")
                or collection.get("translations")
                or []
            )
        for item in collection if isinstance(collection, list) else []:
            if isinstance(item, dict):
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                values.extend((
                    item.get("title"), item.get("name"),
                    data.get("title"), data.get("name"), data.get("english_name"),
                ))
            else:
                values.append(item)
    return values


def normalize_audit_date(value: object = None, *, reference_date: date | None = None) -> str:
    today = reference_date if reference_date is not None else datetime.now().astimezone().date()
    if value is None:
        return today.isoformat()
    if not isinstance(value, str):
        raise ValueError("as_of 必须是 YYYY-MM-DD 日期")
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError("as_of 必须是 YYYY-MM-DD 日期") from exc
    if parsed > today:
        raise ValueError("as_of 不能晚于今天")
    return parsed.isoformat()


def episode_audit_library(data: Mapping[str, Any]) -> str:
    """指定库的审计以实际命中的库名为准。全库核验不绑定单个来源。"""
    requested = data.get("library_name") or ""
    if not requested:
        return ""
    for source in data.get("sources") or []:
        if not isinstance(source, dict) or source.get("status") not in {"ready", "unmapped"}:
            continue
        name = source.get("library_name")
        if isinstance(name, str) and name.strip():
            return " ".join(unicodedata.normalize("NFKC", name).split())
    return requested


def normalize_episode_verification(value: Any) -> dict[str, Any] | None:
    """解析服务端冻结的最小复核目标；格式合法不代表已经审计确认缺集。"""
    required = {"title", "tmdb_id", "season", "episode", "as_of"}
    if not isinstance(value, dict) or set(value) not in (required, required | {"library_name"}):
        return None
    normalized: dict[str, Any] = {}
    for name, maximum in (("title", 120), ("library_name", 80)):
        raw = value.get(name, "")
        if not isinstance(raw, str):
            return None
        text = " ".join(unicodedata.normalize("NFKC", raw).split())
        if (raw or name == "title") and (
            not text or any(unicodedata.category(char).startswith("C") for char in text)
        ):
            return None
        normalized[name] = text[:maximum]
    tmdb_id = str(value.get("tmdb_id") or "").strip()
    if not tmdb_id.isascii() or not tmdb_id.isdigit() or not 1 <= len(tmdb_id) <= 10:
        return None
    normalized["tmdb_id"] = tmdb_id
    for name, maximum in (("season", 100), ("episode", 1000)):
        raw = value[name]
        if isinstance(raw, bool):
            return None
        try:
            number = int(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if not 1 <= number <= maximum:
            return None
        normalized[name] = number
    try:
        normalized["as_of"] = normalize_audit_date(str(value["as_of"] or "").strip())
    except ValueError:
        return None
    return normalized
