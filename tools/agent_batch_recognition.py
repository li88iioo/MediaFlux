"""离线识别基准。以同一份合成目录响应 TMDBClient，不向识别器传递标注或分组答案。"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
from typing import TYPE_CHECKING, Generator

if TYPE_CHECKING:
    from app.modules.scraper import TMDBScraper

DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/agent_batch_recognition.json"
_BASE = "https://frozen-catalog.invalid"


def frozen_season(catalog: list[dict], tmdb_id: str, season: int) -> dict:
    """仅从合成季目录构造逐集资料，允许季头声明的集数与实际可见集号不一致。"""
    for item in catalog:
        if item["media_type"] != "tv" or str(item["id"]) != tmdb_id:
            continue
        for row in item["seasons"]:
            if row["season_number"] != season:
                continue
            numbers = row.get("episode_numbers", range(1, row["episode_count"] + 1))
            return {
                "season_number": season, "name": f"Season {season}",
                "episodes": [
                    {"id": int(tmdb_id) * 10000 + season * 100 + number,
                     "season_number": season, "episode_number": number, "name": f"第 {number} 集"}
                    for number in numbers
                ],
            }
    return {}


def _key(title: str) -> str:
    return "".join(char for char in title.casefold() if char.isalnum())


class _FrozenSession:
    """仅在内存中响应搜索、详情与季列表。检索为片名或别名子串，排序沿用目录顺序。"""

    def __init__(self, catalog: list[dict]):
        self.catalog = catalog
        self.details = {}
        self.labels = {}
        for item in catalog:
            key = item["media_type"], str(item["id"])
            if key in self.details:
                raise ValueError(f"重复的合成目录标识 {key}")
            labels = [item.get(k, "") for k in ("name", "original_name", "title", "original_title")]
            labels.extend(alias["title"] for alias in item.get("alternative_titles", {}).get("results", []))
            self.labels[key] = [_key(value) for value in labels if value]
            self.details[key] = item
        self.unhandled = False

    def _lookup(self, url, params):
        match url.removeprefix(_BASE).split("/"):
            case ["", "search", "tv" | "movie" as kind]:
                query = _key(params["query"])
                year = params.get("year") or params.get("first_air_date_year")
                results = []
                for key, item in self.details.items():
                    if key[0] != kind or not query or not any(query in title for title in self.labels[key]):
                        continue
                    date = item.get("first_air_date") or item["release_date"]
                    if not year or date[:4] == str(year):
                        results.append({k: v for k, v in item.items()
                                        if k not in {"seasons", "alternative_titles", "number_of_seasons"}})
                return {"results": results}
            case ["", "tv" | "movie" as kind, identifier] if identifier.isdigit():
                return self.details.get((kind, identifier), {})
            case ["", "tv", identifier, "season", number] if identifier.isdigit() and number.isdigit():
                return frozen_season(self.catalog, identifier, int(number))
            case _:
                raise ValueError("未覆盖的 TMDB 路由")

    def get(self, url, *, params, timeout, allow_redirects):
        from requests import Response

        try:
            payload = self._lookup(url, params)
            response = Response()
            response.status_code = 200
            response._content = json.dumps(payload).encode("utf-8")
            return response
        except Exception:
            # Scraper 会把上游异常降级为空结果，不能把夹具故障当作正确拒判。
            self.unhandled = True
            raise


@contextmanager
def frozen_scraper(catalog: list[dict]) -> Generator[TMDBScraper, None, None]:
    from app.clients.tmdb import TMDBClient
    from app.modules.scraper import TMDBScraper

    session = _FrozenSession(catalog)
    client = TMDBClient(api_key="offline", proxy_url="", base_url=_BASE, session=session, retries=0)
    scraper = TMDBScraper(client=client)
    scraper.match_mode = "strict"
    try:
        yield scraper
        if session.unhandled:
            raise RuntimeError("冻结的 TMDB 响应未能覆盖本次请求")
    finally:
        scraper.close()
        client.close()


def _decision(tmdb_id=None, media_type=None, season=None, episode=None) -> dict:
    return {"decision": "accept" if tmdb_id else "abstain", "tmdb_id": tmdb_id,
            "media_type": media_type, "season": season, "episode": episode}


def _review_group(scraper, parent_path, candidate, files, rows):
    """将确定性命中交由生产复核门禁验收，不执行模型审查或整理。"""
    from app.modules.agent_recognition_review import _file_validation
    from app.modules.recognition_review_cases import CaseValidationError, mapping_rows, validate_coverage
    from app.modules.recognition_review_evidence import revalidate_standard_chunk, source_candidate_evidence

    kind, identifier = candidate["media_type"], candidate["tmdb_id"]
    payload = {"directory": parent_path, "files": files, "candidates": [candidate]}
    detail = scraper.get_detail(identifier, kind)
    if str(detail.get("id")) != identifier:
        raise RuntimeError("冻结目录缺少已命中的 TMDB 详情")
    evidence = source_candidate_evidence(scraper, payload, candidate, detail)
    for row, source in zip(rows, evidence["files"], strict=True):
        row["evidence"].update(group_size=len(files), identity=evidence["identity"],
                               position_evidence=source["position_evidence"],
                               effective_position=source["effective_position"])
    reasons = evidence["identity_reasons"] + evidence["position_reasons"]
    validation = _file_validation(payload, evidence["files"])
    if not reasons:
        try:
            if kind == "tv":
                checked = revalidate_standard_chunk(scraper, payload, 0)
                if checked != mapping_rows(validation):
                    reasons.append("research_mapping_changed")
            validate_coverage(payload, validation, through=len(files), media_type=kind)
        except CaseValidationError as exc:
            reasons.append(exc.code)
        except ValueError as exc:
            if str(exc) != "episode_boundary_unverified":
                raise
            reasons.append(str(exc))
    for row, item in zip(rows, validation, strict=True):
        row["evidence"].update(reasons=reasons, coverage_verified=not reasons)
        if not reasons:
            position = (item["target_season"], item["target_episode"]) if kind == "tv" else (None, None)
            row["actual"] = _decision(identifier, kind, *position)


def _recognize(scraper, parent_path: str, filenames: list[str]) -> list[dict]:
    """下游只能看到原始名称与目录。电影和剧集依实际命中分组，拒判不提升为命中。"""
    from app.modules.recognition_service import inspect_filenames_arguments

    inspect_filenames_arguments({"filenames": filenames, "parent_path": parent_path})
    groups = defaultdict(list)
    rows = []
    for index, name in enumerate(filenames):
        match = scraper.deterministic_recognize(name, parent_path)
        if match.status in {"request_error", "config_error"} and match.query_variants:
            raise RuntimeError(f"确定性识别环境错误 {match.status}")
        context = match.context
        evidence = {
            "status": match.status, "need_confirm": match.need_confirm,
            "parsed_title": context.normalized_title[:120], "parsed_type": context.media_type,
            "confidence": match.confidence, "threshold": match.threshold,
            "candidate_ids": [c.tmdb_id for c in match.candidates],
            "source_position": {"season": context.season, "episode": context.episode},
            "reasons": match.rejected_constraints or [match.threshold_decision.get("reason")
                                                       if match.status == "low_confidence" else match.status],
        }
        rows.append({"actual": _decision(), "evidence": evidence})
        if match.status == "matched" and not match.need_confirm and match.tmdb_id:
            groups[(match.media_type, match.tmdb_id)].append((index, match))
    for (kind, identifier), members in groups.items():
        first = members[0][1]
        candidate = {"provider": first.provider, "media_type": kind, "tmdb_id": identifier,
                     "title": first.title, "year": first.year}
        files = [{"name": filenames[i], **rows[i]["evidence"]["source_position"]} for i, _ in members]
        _review_group(scraper, parent_path, candidate, files, [rows[i] for i, _ in members])
    return rows


def _expected(case_id: str, label) -> dict:
    if label is None:
        return _decision()
    if isinstance(label, list) and len(label) == 4:
        identifier, kind, season, episode = label
        if isinstance(identifier, str) and identifier.isdigit() and int(identifier) > 0 and (
            (kind == "movie" and season is None and episode is None)
            or (kind == "tv" and type(season) is int and 0 <= season <= 99
                and type(episode) is int and episode > 0)
        ):
            return _decision(*label)
    raise ValueError(f"无效的人工标注 {case_id}")


def _manifest(fixture: dict) -> list[dict]:
    rows: list[dict] = []
    batches = set()
    for batch in fixture["batches"]:
        key = batch["batch_id"]
        if not key or key in batches or not batch["files"]:
            raise ValueError(f"批次标识重复或批次为空 {key}")
        batches.add(key)
        for item in batch["files"]:
            rows.append({
                "case_id": item["case_id"], "batch_id": key,
                "tags": [*batch["tags"], *item.get("tags", [])],
                "filename": item["filename"], "parent_path": batch["parent_path"],
            })
    ids = {row["case_id"] for row in rows}
    if not rows or not all(ids) or len(ids) != len(rows) or ids != set(fixture["gold"]):
        raise ValueError("文件与人工标注必须按 case_id 非空、一一对应")
    for row in rows:
        row["expected"] = _expected(row["case_id"], fixture["gold"][row["case_id"]])
    return rows


def load_cases(fixture_path: Path = DEFAULT_FIXTURE) -> list[dict]:
    """即使没有任何预测，仍可独立读取应评测的全部文件与人工标注。"""
    return _manifest(json.loads(fixture_path.read_text(encoding="utf-8")))


def run_recognition(fixture_path: Path = DEFAULT_FIXTURE) -> list[dict]:
    """调用者负责创建隔离空库。每个文件返回一行，可单独统计拒判与完整元组命中。"""
    from app import database as db

    if not db._configured_test_mode:
        raise RuntimeError("离线识别评测必须使用临时测试数据库")
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    observations = []
    with frozen_scraper(fixture["catalog"]) as scraper:
        for batch in fixture["batches"]:
            names = [item["filename"] for item in batch["files"]]
            observed = _recognize(scraper, batch["parent_path"], names)
            if len(observed) != len(names):
                raise RuntimeError("识别结果未完整覆盖批次")
            observations.extend(observed)
    return [{**row, **result} for row, result in zip(_manifest(fixture), observations, strict=True)]
