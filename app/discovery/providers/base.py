"""媒体探索 Provider 公共契约与 HTTP 错误映射。"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from app.discovery.models import (
    DiscoveryPage,
    MediaCard,
    ProviderAuthenticationError,
    ProviderInvalidResponse,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)

TimeoutValue = float | tuple[float, float]
DEFAULT_TIMEOUT: tuple[float, float] = (5.0, 15.0)


def provider_http_status(error: Exception) -> int | None:
    """读取由 response_json 保留的原上游状态。"""
    cause = error.__cause__
    if isinstance(cause, requests.HTTPError) and cause.response is not None:
        return cause.response.status_code
    return None


def _retry_after_seconds(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0, math.ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))


def response_json(response: Any, *, expected_type: type = dict) -> Any:
    """校验 HTTP 状态与 JSON 顶层类型，并转换为结构化错误。"""
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
        if status in (401, 403):
            raise ProviderAuthenticationError("上游认证失败") from exc
        retry_after = 0
        if status in (429, 503):
            headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
            retry_after = _retry_after_seconds(str(headers.get("Retry-After") or "0"))
        if status == 429:
            raise ProviderRateLimited("上游请求受限", retry_after=retry_after) from exc
        raise ProviderUnavailable("上游服务不可用", retry_after=retry_after) from exc
    try:
        payload = response.json()
    except (TypeError, ValueError) as exc:
        raise ProviderInvalidResponse("上游返回无效 JSON") from exc
    if not isinstance(payload, expected_type):
        raise ProviderInvalidResponse("上游响应结构无效")
    return payload


def map_request_error(exc: Exception) -> ProviderUnavailable | ProviderTimeout:
    if isinstance(exc, requests.Timeout):
        return ProviderTimeout("上游请求超时")
    return ProviderUnavailable("上游连接失败")


class DiscoveryProvider(ABC):
    """Provider 的最小稳定接口。"""

    name = "unknown"

    @abstractmethod
    def list_items(
        self,
        category: str,
        media_type: str,
        page: int,
        filters: dict[str, Any] | None,
    ) -> DiscoveryPage:
        raise NotImplementedError

    @abstractmethod
    def get_detail(self, external_id: str, media_type: str) -> MediaCard:
        raise NotImplementedError
