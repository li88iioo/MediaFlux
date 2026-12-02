"""可复用的 TMDB HTTP Client。"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

import requests

from app import config as app_config
from app.discovery.models import (
    ProviderInvalidResponse,
    ProviderNotConfigured,
    ProviderUnavailable,
)
from app.discovery.providers.base import (
    DEFAULT_TIMEOUT,
    TimeoutValue,
    map_request_error,
    response_json,
)
from app.logger import get_logger
from app.modules.media_identity import normalize_tmdb_id

logger = get_logger(__name__)
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._~/-]+$")
_DEFAULT_TMDB_API_URL = "https://api.themoviedb.org/3"


class TMDBReadBudgetExceeded(ValueError):
    """宿主只读案例预算耗尽，不是 TMDB 服务健康故障。"""


class TMDBReadBudget:
    def __init__(self, *, deadline_at: float, max_requests: int):
        self.deadline_at = deadline_at
        self.max_requests = max_requests
        self.requests = 0
        self.exhausted = ""
        self.cancellation = None
        self._lock = threading.Lock()

    def reserve(self, *, now: float, deadline_at: float) -> None:
        if self.cancellation is not None:
            self.cancellation.raise_if_cancelled()
        with self._lock:
            if now >= deadline_at:
                self.exhausted = "deadline"
            elif self.requests >= self.max_requests:
                self.exhausted = "requests"
            if self.exhausted:
                raise TMDBReadBudgetExceeded(self.exhausted)
            self.requests += 1


_read_budget: ContextVar[TMDBReadBudget | None] = ContextVar("tmdb_read_budget", default=None)


def current_tmdb_read_budget() -> TMDBReadBudget | None:
    return _read_budget.get()


@contextmanager
def bounded_tmdb_reads(*, deadline_at: float, max_requests: int = 16):
    """每个复核案例独立计数，async/to_thread 拷贝上下文后仍共享安全计数器。"""
    existing = _read_budget.get()
    if existing is not None:
        yield existing
        return
    budget = TMDBReadBudget(deadline_at=deadline_at, max_requests=max_requests)
    token = _read_budget.set(budget)
    try:
        yield budget
    finally:
        _read_budget.reset(token)


def _normalize_path(path: str) -> str:
    raw = (path or "").strip()
    if not raw.startswith("/") or "://" in raw or "?" in raw or "#" in raw:
        raise ValueError("TMDB path must be relative")
    if not _SAFE_PATH_RE.fullmatch(raw):
        raise ValueError("TMDB path contains unsupported characters")
    segments = [segment for segment in raw.split("/") if segment and segment != "."]
    if not segments or any(segment == ".." for segment in segments):
        raise ValueError("TMDB path must be relative")
    return "/" + "/".join(segments)


def _config_get(config: Mapping[str, Any] | Callable[[str, str], Any] | None,
                key: str, default: str = "") -> str:
    if config is None:
        return (app_config.get(key, default) or "")
    if callable(config):
        return str(config(key, default) or "")
    return str(config.get(key, default) or "")


def _normalize_base_url(value: object) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw:
        return _DEFAULT_TMDB_API_URL, ""
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return raw.rstrip("/"), "TMDB API URL 必须是 http:// 或 https:// 地址"
    return raw.rstrip("/"), ""


def close_tmdb_client(client: object | None) -> bool:
    """尽力释放短生命周期 TMDB Client，不让清理异常覆盖业务结果。"""
    if client is None:
        return True
    close = getattr(client, "close", None)
    if not callable(close):
        return True
    try:
        closed = close()
    except Exception as exc:
        logger.warning("关闭 TMDB HTTP Client 失败 type=%s", type(exc).__name__)
        return False
    if closed is False:
        logger.warning("关闭 TMDB HTTP Client 失败，已保留句柄供后续重试")
        return False
    return True


class TMDBClient:
    """服务端 TMDB 客户端；认证参数不会进入调用方返回值。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        language: str = "zh-CN",
        proxy_url: str | None = None,
        timeout: TimeoutValue = DEFAULT_TIMEOUT,
        retries: int = 1,
        session: requests.Session | Any | None = None,
        config: Mapping[str, Any] | Callable[[str, str], Any] | None = None,
    ):
        self.api_key = (
            _config_get(config, "TMDB_API_KEY") if api_key is None else (api_key or "")
        ).strip()
        configured_url = _config_get(
            config, "TMDB_API_URL", _DEFAULT_TMDB_API_URL
        ) if base_url is None else (base_url or "")
        self.base_url, self.config_error = _normalize_base_url(configured_url)
        self.language = (language or "zh-CN")
        self.timeout = timeout
        self.retries = max(0, min(retries, 2))
        self.session = session or requests.Session()
        self._close_call_lock = threading.Lock()
        self._lifecycle_condition = threading.Condition(threading.Lock())
        self._active_requests = 0
        self._closing = False
        self._closed = False

        proxy = (
            _config_get(config, "PROXY_URL") if proxy_url is None else (proxy_url or "")
        ).strip()
        if proxy:
            normalized = proxy if proxy.startswith(("http://", "https://")) else f"http://{proxy}"
            self.session.proxies.update({"http": normalized, "https": normalized})

    @contextmanager
    def _request_operation(self):
        """让关闭与在途 HTTP 请求互斥，且不串行化正常请求。"""
        with self._lifecycle_condition:
            if self._closed or self._closing:
                raise ProviderUnavailable("TMDB Client 已关闭")
            self._active_requests += 1
        try:
            yield
        finally:
            with self._lifecycle_condition:
                self._active_requests = max(0, self._active_requests - 1)
                self._lifecycle_condition.notify_all()

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        with self._request_operation():
            return self._get_open(
                path, params, deadline_at=deadline_at, retries=retries,
            )

    def _get_open(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        if self.config_error:
            raise ProviderNotConfigured(self.config_error)
        if not self.api_key:
            raise ProviderNotConfigured("未配置 TMDB_API_KEY")
        clean_path = _normalize_path(path)
        logger.debug("TMDB request path=%s", clean_path)
        query = dict(params or {})
        query["api_key"] = self.api_key
        query.setdefault("language", self.language)

        attempts = (self.retries if retries is None else max(0, min(retries, 2))) + 1
        budget = _read_budget.get()
        if budget is not None:
            deadline_at = min(deadline_at, budget.deadline_at) if deadline_at is not None else budget.deadline_at
            attempts = 1  # 重试由持久队列负责，读作用域不叠加客户端隐式重试。

        def remaining_time(*, new_request: bool = False) -> float:
            if deadline_at is None:
                return float("inf")
            now = time.monotonic()
            remaining = deadline_at - now
            if budget is not None and (new_request or remaining <= 0):
                budget.reserve(now=now, deadline_at=deadline_at)
            if remaining <= 0:
                raise TMDBReadBudgetExceeded("deadline")
            return remaining

        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                request_timeout: TimeoutValue = self.timeout
                if deadline_at is not None:
                    configured = (
                        max(self.timeout)
                        if isinstance(self.timeout, tuple)
                        else float(self.timeout)
                    )
                    request_timeout = min(configured, remaining_time(new_request=True))
                response = self.session.get(
                    f"{self.base_url}{clean_path}", params=query, timeout=request_timeout,
                    allow_redirects=False,
                )
                remaining_time()
                status = int(getattr(response, "status_code", 0) or 0)
                if 300 <= status < 400:
                    raise ProviderInvalidResponse("TMDB 重定向被拒绝")
                return response_json(response, expected_type=dict)
            except (requests.Timeout, requests.ConnectionError) as exc:
                remaining_time()
                last_error = exc
                if attempt + 1 < attempts:
                    continue
                raise map_request_error(exc) from exc
            except requests.RequestException as exc:
                raise map_request_error(exc) from exc
        raise map_request_error(last_error or requests.RequestException("request failed"))

    def search(
        self,
        title: str,
        year: str,
        media_type: str,
        *,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> list[dict[str, Any]]:
        normalized_type = "tv" if media_type == "tv" else "movie"
        params: dict[str, Any] = {"query": (title or "")}
        if year:
            key = "first_air_date_year" if normalized_type == "tv" else "year"
            params[key] = year
        payload = self.get(
            f"/search/{normalized_type}",
            params,
            deadline_at=deadline_at,
            retries=retries,
        )
        results = payload.get("results", [])
        if not isinstance(results, list):
            raise ProviderInvalidResponse("TMDB 搜索响应结构无效")
        return [item for item in results if isinstance(item, dict)][:10]

    def search_people(
        self, query: str, *, page: int = 1,
        deadline_at: float | None = None, retries: int | None = None,
    ) -> dict[str, Any]:
        """按姓名读取完整TMDB候选页，保留源分页，不筛选或按热度选人。"""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("人物姓名不能为空")
        if type(page) is not int or page < 1:
            raise ValueError("page必须为正整数")
        payload = self.get("/search/person", {"query": query.strip(), "page": page},
                           deadline_at=deadline_at, retries=retries)
        if (not isinstance(payload.get("results"), list)
                or type(payload.get("page")) is not int or payload["page"] != page
                or any(type(payload.get(key)) is not int or payload[key] < 0
                       for key in ("total_pages", "total_results"))):
            raise ProviderInvalidResponse("TMDB人物搜索响应缺少有效候选或分页事实")
        return payload

    def person_movie_credits(
        self, person_id: str, *, deadline_at: float | None = None, retries: int | None = None,
    ) -> dict[str, list[Any]]:
        """读取人物完整电影演职员表；缺表或明确响应身份错配不能当作空作品。"""
        person_id = self._numeric_id(person_id)
        payload = self.get(f"/person/{person_id}/movie_credits", deadline_at=deadline_at, retries=retries)
        if payload.get("id") is not None and str(payload["id"]) != person_id:
            raise ProviderInvalidResponse("TMDB人物作品响应身份不匹配")
        if any(not isinstance(payload.get(key), list) for key in ("cast", "crew")):
            raise ProviderInvalidResponse("TMDB人物作品响应缺少有效cast/crew列表")
        return {key: payload[key] for key in ("cast", "crew")}

    def media_credits(
        self,
        tmdb_id: str,
        media_type: str,
        *,
        season_number: int | None = None,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> dict[str, list[Any]]:
        """读取电影或剧集（可选单季）演职员；剧集使用完整季集聚合端点。"""
        if not isinstance(media_type, str) or media_type not in {"movie", "tv"}:
            raise ValueError("media_type 仅支持 movie 或 tv")
        tmdb_id = self._numeric_id(tmdb_id)
        path = f"/{media_type}/{tmdb_id}"
        if season_number is not None:
            if (
                media_type != "tv"
                or isinstance(season_number, bool)
                or not isinstance(season_number, int)
                or season_number < 0
            ):
                raise ValueError("season_number 仅适用于剧集，必须为非负整数")
            path += f"/season/{season_number}"
        path += "/aggregate_credits" if media_type == "tv" else "/credits"
        payload = self.get(path, deadline_at=deadline_at, retries=retries)
        if season_number is None and payload.get("id") is not None and str(payload["id"]) != tmdb_id:
            raise ProviderInvalidResponse("TMDB演职员响应作品身份不匹配")
        if season_number is not None and "season_number" in payload and payload["season_number"] != season_number:
            raise ProviderInvalidResponse("TMDB演职员响应季号不匹配")
        # 缺字段不能静默变为空列表。
        if any(not isinstance(payload.get(key), list) for key in ("cast", "crew")):
            raise ProviderInvalidResponse("TMDB 演职员响应缺少有效 cast/crew 列表")
        return {key: payload[key] for key in ("cast", "crew")}

    @staticmethod
    def _numeric_id(value: object) -> str:
        return normalize_tmdb_id(value)

    def close(self) -> bool:
        """关闭连接池；在途请求结束后可重试，不抢先拆除其 Session。"""
        with self._close_call_lock:
            with self._lifecycle_condition:
                if self._closed:
                    return True
                self._closing = True
                if self._active_requests:
                    return False

            close = getattr(self.session, "close", None)
            if callable(close):
                try:
                    closed = close()
                except Exception as exc:
                    logger.warning(
                        "关闭 TMDB Session 失败 type=%s", type(exc).__name__
                    )
                    return False
                if closed is False:
                    logger.warning("关闭 TMDB Session 失败，已保留句柄供后续重试")
                    return False
            with self._lifecycle_condition:
                self._closed = True
                self._closing = False
                self._lifecycle_condition.notify_all()
            return True

    def detail(
        self,
        tmdb_id: str,
        media_type: str,
        *,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        normalized_type = "tv" if media_type == "tv" else "movie"
        path = f"/{normalized_type}/{self._numeric_id(tmdb_id)}"
        if deadline_at is None and retries is None:
            return self.get(path)
        return self.get(path, deadline_at=deadline_at, retries=retries)

    def detail_with_alternative_titles(
        self, tmdb_id: str, media_type: str
    ) -> dict[str, Any]:
        normalized_type = "tv" if media_type == "tv" else "movie"
        return self.get(
            f"/{normalized_type}/{self._numeric_id(tmdb_id)}",
            {"append_to_response": "alternative_titles,translations"},
        )

    def tv_season_detail(
        self,
        tmdb_id: str,
        season_number: int,
        *,
        deadline_at: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        if isinstance(season_number, bool) or not isinstance(season_number, int):
            raise ValueError("season_number 必须是整数")
        if not 0 <= season_number <= 100:
            raise ValueError("season_number 必须在 0 到 100 之间")
        path = f"/tv/{self._numeric_id(tmdb_id)}/season/{season_number}"
        if deadline_at is None and retries is None:
            return self.get(path)
        return self.get(path, deadline_at=deadline_at, retries=retries)
