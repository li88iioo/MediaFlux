"""RSS 订阅引擎（mikan 蜜柑计划适配）。

能力：
- MikanParser：feedparser 解析 Mikan RSS，提取标题、下载地址、发布时间与 guid
- RSSEngine：订阅管理、刷新去重，并把 qB/光鸭任务接入统一下载状态机

下载目标由订阅明确选择：qb / guangya；旧订阅的空目标按历史配置读取。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import secrets
import socket
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import rss as rss_repo
from app.config import get_many
from app.indexers.providers.base import magnet_infohash
from app.logger import get_logger
from app.modules import media_identity
from app.modules.media_identity import build_media_key, parse_episode_label
from app.modules.offline import TorrentPreparationError
from app.repositories.rss import (
    RSS_LIBRARY_SKIP_REASON,
    RSSEntryStateChangedError,
    RSSMediaAlreadyClaimedError,
    RSSMediaDownloadInFlight,
    release_unsubmitted_rss_entries,
    rss_retry_source_is_safe,
)
from app.sensitive_data import redact_sensitive_text

logger = get_logger(__name__)

RSS_FAILURE_LABELS = {
    "": "",
    "unknown_failure": "未分类失败",
    "submission_outcome_unknown": "提交结果待确认",
    "qb_outcome_unknown": "qBittorrent 提交结果待确认",
    "guangya_outcome_unknown": "光鸭提交结果待确认",
    "download_failed": "下载失败",
    "invalid_payload": "条目数据无效",
    "torrent_fetch_timeout": "种子文件下载超时",
    "torrent_fetch_failed": "种子文件下载失败",
    "torrent_http_error": "种子下载服务返回 HTTP 错误",
    "torrent_invalid": "种子文件无效",
    "torrent_identity_mismatch": "种子内容与条目资源标识不一致",
    "missing_torrent_url": "条目缺少种子下载地址",
    "qb_rejected": "qBittorrent 拒绝提交",
    "qb_dedupe_busy": "qBittorrent 同一资源正在处理",
    "qb_server_error": "qBittorrent 服务异常",
    "qb_auth_failed": "qBittorrent 认证失败",
    "qb_rate_limited": "qBittorrent 请求受限",
    "qb_unavailable": "qBittorrent 暂不可用",
    "qb_submit_failed": "qBittorrent 提交失败",
    "guangya_submit_failed": "光鸭提交失败",
    "guangya_manifest_unavailable": "光鸭暂未取得文件清单",
    "guangya_unavailable": "光鸭解析服务暂不可用",
    "guangya_rate_limited": "光鸭请求受限",
    "guangya_auth_failed": "光鸭认证失败",
    "guangya_credentials_changed": "光鸭登录凭据已变化，请重新预检",
}

RSS_REFRESH_BUSY_ERROR = "订阅正在刷新，请稍后重试"
RSS_REFRESH_CONFLICT_ERROR = "订阅配置已变化，请重新确认"
_RSS_REFRESH_GATE_LOCK = threading.Lock()
_RSS_REFRESHING_SUBSCRIPTIONS: set[int] = set()
_RSS_CONNECT_TIMEOUT_SECONDS = 10
_RSS_READ_TIMEOUT_SECONDS = 30
_RSS_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_RSS_MAX_SOURCE_URLS = 20
_RSS_MAX_SOURCE_URL_LENGTH = 2048
_RSS_MAX_SOURCE_TOTAL_LENGTH = 16 * 1024
_RSS_MAX_REDIRECTS = 3
_RSS_REFRESH_DEADLINE_SECONDS = 90.0
_RSS_DOWNLOAD_BATCH_SIZE = 20
_RSS_AUTO_DOWNLOAD_MAX_ENTRIES = 100
_RSS_AUTO_DOWNLOAD_DEADLINE_SECONDS = 120.0


def validate_rss_source_url(value: str, *, resolve: bool = False) -> str:
    """校验 RSS 上游边界；网络请求前必须启用公网 DNS 校验。"""
    return _validate_rss_fetch_url(value, resolve=resolve)


def _validate_rss_fetch_url(
    value: object, *, resolve: bool = False, allow_http: bool = False,
) -> str:
    """复用公网校验；仅种子传输可启用 HTTP，订阅入口始终保持 HTTPS-only。"""
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > _RSS_MAX_SOURCE_URL_LENGTH:
        raise ValueError("RSS URL 长度无效")
    parsed = urlsplit(normalized)
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if (
        parsed.scheme.lower() not in ({"http", "https"} if allow_http else {"https"})
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.port not in (None, default_port)
    ):
        protocols = "HTTP(S)" if allow_http else "HTTPS"
        raise ValueError(f"RSS URL 仅支持不含凭据和片段的 {protocols} 地址")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise ValueError("RSS URL 不允许访问本机或内网地址")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise ValueError("RSS URL 不允许访问本机或内网地址")
    if resolve:
        _resolve_public_rss_addresses(host, default_port)
    return normalized


def _resolve_public_rss_addresses(
    host: str, port: int = 443,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """解析并返回稳定排序的公网地址；调用方必须把连接固定到返回值。"""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        addresses = {
            literal
        } if literal is not None else {
            ipaddress.ip_address(str(record[4][0]).split("%", 1)[0])
            for record in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
    except (OSError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("RSS URL 域名解析失败") from exc
    if not addresses or any(address is None or not address.is_global for address in addresses):
        raise ValueError("RSS URL 不允许访问本机或内网地址")
    return sorted(
        (address for address in addresses if address is not None),
        key=lambda address: (address.version, str(address)),
    )


def _pinned_rss_request_target(
    url: str, *, allow_http: bool = False,
) -> tuple[str, httpx.URL, dict[str, str], dict]:
    """返回逻辑 URL 与固定公网 IP 的实际请求参数，消除 DNS 重绑定窗口。"""
    logical_url = _validate_rss_fetch_url(url, allow_http=allow_http)
    parsed = httpx.URL(logical_url)
    host = (parsed.host or "").rstrip(".").lower()
    port = parsed.port or (80 if parsed.scheme == "http" else 443)
    address = _resolve_public_rss_addresses(host, port)[0]
    request_url = parsed.copy_with(host=str(address))
    return logical_url, request_url, {"Host": host}, {"sni_hostname": host}


def _fetch_rss_payload(
    url: str, *, user_agent: str, timeout_seconds: float | None = None,
    allow_http: bool = False,
) -> tuple[bytes, dict[str, str]]:
    """固定地址、有界拉取 RSS/种子；HTTP 仅由种子入口显式启用。"""
    current_url = _validate_rss_fetch_url(url, allow_http=allow_http)
    budget = max(
        0.1,
        float(timeout_seconds)
        if timeout_seconds is not None else float(_RSS_READ_TIMEOUT_SECONDS),
    )
    deadline = time.monotonic() + budget
    with httpx.Client(
        timeout=httpx.Timeout(
            _RSS_READ_TIMEOUT_SECONDS,
            connect=_RSS_CONNECT_TIMEOUT_SECONDS,
        ),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": user_agent},
        limits=httpx.Limits(max_keepalive_connections=0),
    ) as client:
        for redirect_count in range(_RSS_MAX_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RSS 刷新超过本轮时间预算")
            logical_url, request_url, request_headers, extensions = (
                _pinned_rss_request_target(current_url, allow_http=allow_http)
            )
            attempt_timeout = httpx.Timeout(
                min(float(_RSS_READ_TIMEOUT_SECONDS), remaining),
                connect=min(float(_RSS_CONNECT_TIMEOUT_SECONDS), remaining),
            )
            with client.stream(
                "GET",
                request_url,
                headers=request_headers,
                extensions=extensions,
                timeout=attempt_timeout,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = str(response.headers.get("Location") or "").strip()
                    if not location or redirect_count >= _RSS_MAX_REDIRECTS:
                        raise ValueError("RSS 重定向无效或超过上限")
                    next_url = _validate_rss_fetch_url(
                        urljoin(logical_url, location), allow_http=allow_http,
                    )
                    previous, following = httpx.URL(logical_url), httpx.URL(next_url)
                    if previous.scheme == "https" and following.scheme == "http":
                        raise ValueError("RSS 重定向不允许从 HTTPS 降级到 HTTP")
                    if (previous.scheme, previous.host, previous.port) != (
                        following.scheme, following.host, following.port,
                    ):
                        # Cookie jar 看到的是固定 IP，不能让同 IP 的不同来源共享认证。
                        client.cookies.clear()
                    current_url = next_url
                    continue
                response.raise_for_status()
                declared_size = response.headers.get("Content-Length")
                if declared_size:
                    try:
                        declared_bytes = int(declared_size)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("RSS 响应长度无效") from exc
                    if declared_bytes < 0 or declared_bytes > _RSS_MAX_RESPONSE_BYTES:
                        raise ValueError("RSS 响应体过大")
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("RSS 刷新超过本轮时间预算")
                    if not chunk:
                        continue
                    payload.extend(chunk)
                    if len(payload) > _RSS_MAX_RESPONSE_BYTES:
                        raise ValueError("RSS 响应体过大")
                headers = {key: value for key, value in response.headers.items()}
                headers.setdefault("content-location", logical_url)
                return bytes(payload), headers
    raise ValueError("RSS 重定向超过上限")


def validate_rss_source_urls(value: object) -> str:
    """规范化订阅 URL 列表并限制单订阅的网络工作量。"""
    raw = str(value or "").strip()
    if not raw or len(raw) > _RSS_MAX_SOURCE_TOTAL_LENGTH:
        raise ValueError("RSS URL 列表为空或过长")
    urls = [line.strip() for line in raw.splitlines() if line.strip()]
    if not urls or len(urls) > _RSS_MAX_SOURCE_URLS:
        raise ValueError(f"每个订阅最多配置 {_RSS_MAX_SOURCE_URLS} 个 RSS URL")
    return "\n".join(validate_rss_source_url(url) for url in urls)


def rss_subscription_refresh_revision(subscription) -> str:
    """计算刷新相关配置的稳定版本，不暴露订阅 URL 或过滤词。"""
    import hashlib

    def value(key: str, default=""):
        try:
            return subscription[key]
        except (KeyError, IndexError, TypeError):
            return default

    payload = {
        "id": int(value("id", "")),
        "updated_at": str(value("updated_at", "") or ""),
        "enabled": int(value("enabled", 0) or 0),
        "refresh_interval_minutes": int(value("refresh_interval_minutes", 0) or 0),
        "urls": str(value("urls", "") or ""),
        "parser": str(value("parser", "") or ""),
        "exclude_keywords": str(value("exclude_keywords", "") or ""),
        "action": str(value("action", "") or ""),
        "download_method": str(value("download_method", "") or ""),
        "qb_save_path": str(value("qb_save_path", "") or ""),
        "gy_target_dir": str(value("gy_target_dir", "") or ""),
        "gy_target_dir_name": str(value("gy_target_dir_name", "") or ""),
        "media_tmdb_id": str(value("media_tmdb_id", "") or ""),
        "media_default_season": int(value("media_default_season", 1)),
        "skip_existing_episodes": int(value("skip_existing_episodes", 0) or 0),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _try_acquire_rss_refresh(sub_id: int) -> bool:
    with _RSS_REFRESH_GATE_LOCK:
        if sub_id in _RSS_REFRESHING_SUBSCRIPTIONS:
            return False
        _RSS_REFRESHING_SUBSCRIPTIONS.add(sub_id)
        return True


def _release_rss_refresh(sub_id: int) -> None:
    with _RSS_REFRESH_GATE_LOCK:
        _RSS_REFRESHING_SUBSCRIPTIONS.discard(sub_id)


_RSS_DEFAULT_KEYS = ("QB_CATEGORY", "RSS_DOWNLOAD_METHOD")


def _rss_defaults_from(values: Mapping[str, str]) -> dict[str, str]:
    method = (values["RSS_DOWNLOAD_METHOD"] or "qb").strip().lower()
    return {
        "category": (values["QB_CATEGORY"] or ""),
        "default_method": method if method in {"qb", "guangya"} else "qb",
    }


def rss_download_defaults() -> dict[str, str]:
    """统一 qB 分类及旧订阅空目标的读取兼容；新订阅始终保存明确目标。"""
    return _rss_defaults_from(get_many(_RSS_DEFAULT_KEYS, {"RSS_DOWNLOAD_METHOD": "qb"}))


def capture_rss_qb_runtime_config() -> tuple[dict, str]:
    """冻结一次 RSS → qB 提交所需的运行时配置。"""
    from app.modules.qb_control import QB_DOWNLOAD_KEYS, qb_download_runtime

    values = get_many((*QB_DOWNLOAD_KEYS, "RSS_DOWNLOAD_METHOD"), {"RSS_DOWNLOAD_METHOD": "qb"})
    runtime = {**qb_download_runtime(values), **_rss_defaults_from(values)}
    if not runtime["url"]:
        return runtime, "未配置 qBittorrent 地址"
    return runtime, ""


def _safe_download_source_marker(url: str) -> str:
    """只记录协议类型，避免把磁力哈希、私有 tracker 或 passkey 写入日志。"""
    normalized = (url or "").strip().lower()
    if normalized.startswith("magnet:"):
        return "[magnet]"
    if normalized.startswith("https://"):
        return "[https]"
    if normalized.startswith("http://"):
        return "[http]"
    return "[torrent]" if normalized else ""



def rss_entry_delivery(entry) -> dict:
    """公开当前请求的交付状态；不返回源链接、种子或原始异常正文。"""
    row = dict(entry)
    return {
        "request_id": int(row.get("delivery_request_id") or 0),
        "status": str(row.get("delivery_status") or ""),
        "backend_status": str(row.get("delivery_backend_status") or ""),
        "failed": bool(row.get("delivery_failed")),
        "retryable": bool(row.get("delivery_retryable")),
        "review_required": bool(row.get("delivery_review_required")) or (
            not row.get("delivery_request_id") and row.get("failure_code") in rss_repo.RSS_UNCERTAIN_CODES
        ),
        "error": redact_sensitive_text(str(row.get("delivery_error") or ""))[:500],
    }


def _rss_retry_rejection_error(admission: dict[str, Any]) -> str:
    """只翻译仓储准入结果，不在 Python 中重算冷却、次数或后端规则。"""
    reason = str(admission.get("retry_reason") or "")
    failure_code = str(admission.get("failure_code") or "")
    if reason == "cooldown":
        failure = {
            "qb_rate_limited": "上次 qBittorrent 请求受限",
            "guangya_rate_limited": "上次光鸭请求受限",
            "torrent_fetch_timeout": "上次读取种子超时",
            "torrent_fetch_failed": "上次读取种子发生网络或传输错误",
            "torrent_http_error": "上次种子服务器返回 HTTP 错误",
        }.get(failure_code, "上次下载失败")
        return (f"{failure}，重试冷却尚未结束，请等待 {admission['retry_after']} 秒后再试"
                f"（可重试时间：{admission['retry_at']}）")
    if reason == "not_retryable":
        return {
            "qb_auth_failed": "qBittorrent 鉴权失败，请检查下载器凭据后再处理",
            "guangya_auth_failed": "光鸭鉴权失败，请检查账号或令牌后再处理",
            "torrent_invalid": "种子内容无效或损坏，请核对或更换下载来源",
            "torrent_identity_mismatch": "种子内容与链接中的 BT 身份不一致，请核对下载来源",
            "missing_torrent_url": "条目缺少种子下载链接，请检查订阅源",
            "invalid_payload": "条目数据或下载链接格式无效，请检查订阅源",
            "unknown_failure": "失败原因未记录，需先核验下载状态，勿直接重复提交",
        }.get(failure_code, "该失败尚不能确认可重试，请先核验下载状态")
    return {
        "retry_limit": f"已达到 {admission.get('retry_limit')} 次重试上限，请检查失败原因后手动处理该条目",
        "backend_mismatch": "失败分类与当前下载后端不匹配，请检查订阅的下载方式",
        "review_required": "原下载仍在处理或提交结果待核验，请在下载中心核验，勿重复提交",
        "invalid_failed_at": "失败时间缺失或无效，无法确定重试冷却截止时间，请核对该条目",
        "subscription_missing": "条目所属订阅已不存在，无法安全重试，请核对订阅状态",
        "not_found": "条目不存在",
    }.get(reason, "条目正在提交或已被处理")


class _RSSAutoDeliveryCancelled(asyncio.CancelledError):
    """自动轮次的订阅配置已经失效。"""


@dataclass
class RSSEntry:
    """单条 RSS 条目。"""
    title: str
    link: str = ""
    guid: str = ""
    pub_date: str = ""
    torrent_url: str = ""          # 种子直链（磁力或 .torrent）
    episode: str = ""              # 解析出的集数信息（如 S01E01）
    release_group: str = ""        # 发布组
    resolution: str = ""           # 分辨率
    series_title: str = ""         # 解析出的作品名，仅用于识别混合 RSS
    content_type: str = ""         # 选中的 enclosure MIME，不作为可信BT身份


class MikanParser:
    """蜜柑计划 RSS 解析器。"""

    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    def __init__(self) -> None:
        self.last_error_code = ""
        self._refresh_timeout_seconds: float | None = None

    def parse(
        self, url: str, *, timeout_seconds: float | None = None,
    ) -> list[RSSEntry]:
        """拉取并解析一个 mikan RSS 源，返回条目列表。"""
        self.last_error_code = ""
        try:
            payload, response_headers = _fetch_rss_payload(
                url,
                user_agent=self.USER_AGENT,
                timeout_seconds=(
                    timeout_seconds
                    if timeout_seconds is not None else self._refresh_timeout_seconds
                ),
            )
            feed = feedparser.parse(payload, response_headers=response_headers)
        except Exception as exc:
            self.last_error_code = "fetch_failed"
            logger.error("RSS 拉取失败 type=%s", type(exc).__name__)
            return []

        # 空的有效订阅是正常结果。HTTP 成功也可能只返回登录页或错误正文。
        if not feed.get("version") or (feed.bozo and not feed.entries):
            self.last_error_code = "parse_failed"
            logger.warning(
                "RSS 解析异常 type=%s",
                type(feed.bozo_exception).__name__ if feed.bozo else "unrecognized_feed",
            )
            return []

        entries: list[RSSEntry] = []
        for raw_entry in feed.entries:
            it: Mapping[str, Any] = raw_entry
            torrent, content_type = self._extract_download(it)
            guid = it.get("id") or it.get("guid") or it.get("link") or it.get("title", "")
            pub = rss_repo.rss_publication_time(it.get("published") or it.get("updated")) or ""
            title = it.get("title", "").strip()
            if not title:
                continue
            info = self._parse_title(title)
            entries.append(RSSEntry(
                title=title,
                link=it.get("link", ""),
                guid=guid,
                pub_date=pub,
                torrent_url=torrent,
                content_type=content_type,
                episode=info.get("episode", ""),
                release_group=info.get("release_group", ""),
                resolution=info.get("resolution", ""),
                series_title=info.get("series_title", ""),
            ))
        logger.info("RSS 解析完成: %s 条", len(entries))
        return entries

    @staticmethod
    def _extract_download(entry) -> tuple[str, str]:
        from app.modules.offline import _is_http_torrent_url

        enclosures = [
            (str(enc.get("href") or "").strip(), str(enc.get("type") or "").strip())
            for enc in (getattr(entry, "enclosures", []) or []) if enc.get("href")
        ]
        for href, mime in enclosures:
            if href.lower().startswith("magnet:?") or _is_http_torrent_url(href, mime):
                return href, mime
        # 保留普通 HTTP 媒体下载，影音附件仍优先于 link 回退。
        for href, mime in enclosures:
            if mime.lower().startswith(("video/", "audio/")):
                return href, mime
        # BT link 优先于图片等伴随附件，但不覆盖上面已识别的影音附件。
        link = str(entry.get("link") or "").strip()
        if link.lower().startswith("magnet:?") or _is_http_torrent_url(link):
            return link, ""
        if enclosures:
            return enclosures[0]
        return link, ""

    @staticmethod
    def _parse_title(title: str) -> dict:
        """用 guessit 解析标题中的集数/分辨率/发布组。失败不影响主流程。"""
        try:
            from guessit import guessit
            info = guessit(title)
            labels = []
            for prefix, value in (("S", info.get("season")), ("E", info.get("episode", info.get("absolute_episode")))):
                if value is None:
                    continue
                numbers = [int(number) for number in value] if isinstance(value, (list, tuple)) else [int(value)]
                parts = [f"{prefix}{number:02d}" for number in numbers]
                contiguous = len(numbers) > 1 and numbers == list(range(numbers[0], numbers[-1] + 1))
                labels.append(f"{parts[0]}-{parts[-1]}" if contiguous else ",".join(parts))
            series_title = info.get("title", "")
            if isinstance(series_title, (list, tuple)):
                series_title = series_title[-1] if series_title else ""
            return {
                "episode": "".join(labels),
                "release_group": str(info.get("release_group", "") or ""),
                "resolution": str(info.get("screen_size", "") or ""),
                "series_title": str(series_title or "").strip(),
            }
        except Exception:
            return {}


class RSSEngine:
    """RSS 订阅引擎：刷新、去重、下载联动。"""

    def __init__(self, *, tmdb_client=None):
        self.parser = MikanParser()
        self.feed_failure_id = ""
        self._tmdb_client = tmdb_client
        self._owns_tmdb_client = tmdb_client is None

    def close(self) -> None:
        """释放本实例按需创建的 TMDB 连接池；注入客户端由调用方管理。"""
        if not self._owns_tmdb_client:
            return
        client = self._tmdb_client
        self._tmdb_client = None
        if client is None:
            return
        from app.clients.tmdb import close_tmdb_client

        close_tmdb_client(client)

    @staticmethod
    def _series_identity_key(value: str) -> str:
        """生成仅用于混合 RSS 防误绑的保守作品键。"""
        normalized = unicodedata.normalize("NFKC", (value or "")).casefold()
        return re.sub(r"[^0-9a-z\u3040-\u30ff\u3400-\u9fff]+", "", normalized)

    @staticmethod
    def _tmdb_title_values(detail: dict) -> list[str]:
        """提取 TV detail 中可证明同一作品身份的正式名、原始名与别名。"""
        values: list[object] = [
            detail.get("name"),
            detail.get("original_name"),
        ]

        values.extend(media_identity.tmdb_alias_values(detail))
        return list(dict.fromkeys(
            str(value).strip() for value in values if str(value or "").strip()
        ))

    def _bound_tv_title_keys(self, tmdb_id: str) -> tuple[set[str], bool]:
        """读取绑定 TV 的可信标题集合；网络/配置异常时失败关闭。"""
        try:
            if self._tmdb_client is None:
                from app.clients.tmdb import TMDBClient

                self._tmdb_client = TMDBClient()
            detail = self._tmdb_client.detail_with_alternative_titles(tmdb_id, "tv")
        except Exception as exc:
            logger.warning(
                "RSS TMDB 标题核验失败 tmdb=%s error=%s",
                tmdb_id,
                type(exc).__name__,
            )
            return set(), False
        if not isinstance(detail, dict):
            return set(), False
        try:
            detail_id = str(int(detail.get("id", "")))
            expected_id = str(int(tmdb_id))
        except (TypeError, ValueError):
            return set(), False
        if detail_id != expected_id:
            return set(), False
        keys = {
            self._series_identity_key(value)
            for value in self._tmdb_title_values(detail)
        }
        keys.discard("")
        return keys, bool(keys)

    @staticmethod
    def _existing_library_episodes(tmdb_id: str) -> tuple[set[tuple[int, int]], dict[str, int]]:
        """读取精确 TMDB 身份的正向库存；不可用时不猜测、不阻断刷新。"""
        from app.services import inspect_series_episode_inventory_by_tmdb

        sources = inspect_series_episode_inventory_by_tmdb(
            tmdb_id, max_episodes=2000, include_specials=True
        )
        positions: set[tuple[int, int]] = set()
        ready = unavailable = truncated = 0
        for source in sources:
            status = str(source.get("status") or "")
            truncated += bool(source.get("truncated"))
            if status == "ready":
                ready += 1
                positions.update(
                    (int(item[0]), int(item[1]))
                    for item in source.get("episodes") or []
                    if isinstance(item, (list, tuple)) and len(item) == 2
                )
            elif status == "unavailable":
                unavailable += 1
        return positions, {
            "sources": len(sources), "ready": ready,
            "unavailable": unavailable, "truncated": truncated,
        }

    # ===== 刷新 =====
    def refresh(
        self, sub_id: int, *, expected_revision: str = "", scheduled: bool = False,
        check_cancelled: Callable[[], None] | None = None,
    ) -> dict:
        """刷新单个订阅：同一进程内按订阅单飞，去重入库并返回统计。"""
        if check_cancelled is not None:
            check_cancelled()
        if not _try_acquire_rss_refresh(sub_id):
            return {"error": RSS_REFRESH_BUSY_ERROR, "busy": True}

        try:
            # 获取单飞门后重新读取配置，以门内快照作为本次刷新边界。
            # 这既避免确认版本在排队期间失效后仍继续执行，也保证解析
            # 全程使用同一份订阅配置。
            sub = rss_repo.get_rss_subscription(sub_id, due_only=scheduled)
            if scheduled and sub is None:
                return {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True}
            if not sub:
                return {"error": "订阅项不存在"}
            urls = [u.strip() for u in (sub["urls"] or "").splitlines() if u.strip()]
            if not urls:
                return {"error": "订阅项无 URL"}
            revision = rss_subscription_refresh_revision(sub)
            if expected_revision and not secrets.compare_digest(
                revision, expected_revision
            ):
                return {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True}

            exclude = self._split_keywords(sub["exclude_keywords"])
            media_tmdb_id = str(sub["media_tmdb_id"] or "").strip()
            default_season = int(
                sub["media_default_season"]
                if sub["media_default_season"] is not None
                else 1
            )
            skip_existing_requested = bool(sub["skip_existing_episodes"] and media_tmdb_id)
            library_positions: set[tuple[int, int]] = set()
            library_check = {"sources": 0, "ready": 0, "unavailable": 0, "truncated": 0}
            failed_sources = 0
            parsed_entries: list[tuple[str, RSSEntry]] = []
            refresh_deadline = time.monotonic() + _RSS_REFRESH_DEADLINE_SECONDS
            for index, url in enumerate(urls):
                if check_cancelled is not None:
                    check_cancelled()
                remaining = refresh_deadline - time.monotonic()
                if remaining <= 0:
                    failed_sources += len(urls) - index
                    break
                if isinstance(self.parser, MikanParser):
                    self.parser._refresh_timeout_seconds = remaining
                try:
                    entries = self.parser.parse(url)
                finally:
                    if isinstance(self.parser, MikanParser):
                        self.parser._refresh_timeout_seconds = None
                parser_error = getattr(self.parser, "last_error_code", "")
                if isinstance(parser_error, str) and parser_error:
                    failed_sources += 1
                    continue
                feed_key = rss_repo.feed_key(sub["parser"], url)
                parsed_entries.extend((feed_key, entry) for entry in entries)
            if check_cancelled is not None:
                check_cancelled()
            series = [self._series_identity_key(entry.series_title) for _, entry in parsed_entries if entry.episode]
            series_keys = set(series) - {""}
            unresolved_series_count = series.count("")
            binding_allowed = bool(media_tmdb_id and len(series_keys) == 1 and not unresolved_series_count)
            binding_bypass_reason = ""
            if binding_allowed:
                bound_title_keys, titles_verified = self._bound_tv_title_keys(media_tmdb_id)
                if not titles_verified:
                    binding_allowed = False
                    binding_bypass_reason = "tmdb_title_unverified"
                elif next(iter(series_keys)) not in bound_title_keys:
                    binding_allowed = False
                    binding_bypass_reason = "tmdb_title_mismatch"
            media_binding_bypassed = bool(
                media_tmdb_id and parsed_entries and not binding_allowed
            )
            if media_binding_bypassed and not binding_bypass_reason:
                if len(series_keys) > 1:
                    binding_bypass_reason = "mixed_feed"
                elif unresolved_series_count:
                    binding_bypass_reason = "series_unresolved"
                else:
                    binding_bypass_reason = "episode_unresolved"
            mixed_feed_bypassed = binding_bypass_reason == "mixed_feed"
            skip_existing = (skip_existing_requested and binding_allowed)
            if check_cancelled is not None:
                check_cancelled()
            if skip_existing:
                library_positions, library_check = self._existing_library_episodes(media_tmdb_id)
            elif media_binding_bypassed:
                logger.warning(
                    "RSS 无法安全确认单一剧目，已跳过 TMDB 绑定 "
                    "sub#%s reason=%s detected_series=%s unresolved_series=%s",
                    sub_id, binding_bypass_reason, len(series_keys), unresolved_series_count,
                )

            total, new, skipped = 0, 0, 0
            library_skipped = semantic_duplicates = identity_unresolved = 0
            # 网络抓取、TMDB 识别及库存查询已结束；持有写锁后再校验快照，
            # 条目（含语义重开）与刷新时间共用此事务，失败时整批回滚。
            if check_cancelled is not None:
                check_cancelled()
            with db.get_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = rss_repo.get_rss_subscription(sub_id, connection=conn)
                if current is None or not secrets.compare_digest(
                    rss_subscription_refresh_revision(current), revision
                ):
                    return {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True}
                # 绑定本次周期失败。刷新锁释放后，手动成功或配置变化可在登记告警前撤销它。
                self.feed_failure_id = secrets.token_hex(16) if scheduled and failed_sources else ""
                if failed_sources == len(urls):
                    if scheduled:
                        db.kv_set_conn(conn, rss_repo.feed_failure_key(sub_id), self.feed_failure_id)
                    if current["enabled"] and (current["refresh_interval_minutes"] or 0) > 0:
                        rss_repo.defer_failed_rss_refresh(conn, sub_id)
                    if check_cancelled is not None:
                        check_cancelled()
                    logger.warning("RSS 刷新失败 sub#%s: 全部 %s 个源不可用", sub_id, failed_sources)
                    return {
                        "error": "RSS 源暂时不可用，请稍后重试",
                        "error_code": "all_sources_failed",
                        "failed_sources": failed_sources,
                    }
                for feed_key, entry in parsed_entries:
                    if check_cancelled is not None:
                        check_cancelled()
                    total += 1
                    if self._excluded(entry.title, exclude):
                        skipped += 1
                        continue
                    position = parse_episode_label(
                        entry.episode, default_season=default_season
                    ) if binding_allowed else None
                    media_key = ""
                    automatic_skip_reason = ""
                    if position is not None:
                        media_key = build_media_key(
                            media_tmdb_id, "tv", position[0], position[1]
                        )
                        if skip_existing and position in library_positions:
                            automatic_skip_reason = RSS_LIBRARY_SKIP_REASON
                    elif media_tmdb_id and binding_allowed:
                        identity_unresolved += 1

                    inserted = rss_repo.add_rss_entry_with_media(
                        sub_id=sub_id,
                        title=entry.title,
                        guid=entry.guid,
                        feed_key=feed_key,
                        pub_date=entry.pub_date,
                        payload=json.dumps({
                            "link": entry.link,
                            "torrent_url": entry.torrent_url,
                            "content_type": entry.content_type,
                            "episode": entry.episode,
                            "release_group": entry.release_group,
                            "resolution": entry.resolution,
                            "series_title": entry.series_title,
                        }, ensure_ascii=False),
                        media_key=media_key,
                        tmdb_id=media_tmdb_id if binding_allowed and entry.episode else "",
                        season=position[0] if position is not None else None,
                        episode=position[1] if position is not None else None,
                        skip_reason=automatic_skip_reason,
                        reassess_library_skip=bool(binding_allowed and entry.episode and (
                            position is None or not skip_existing or (
                                library_check["sources"] and not library_check["unavailable"] and not library_check["truncated"]
                            )
                        )),
                        connection=conn,
                    )
                    if inserted.get("id") is not None:
                        new += 1
                    reason = inserted.get("skip_reason")
                    if reason:
                        skipped += 1
                        if reason == RSS_LIBRARY_SKIP_REASON:
                            library_skipped += 1
                        else:
                            semantic_duplicates += 1
                if check_cancelled is not None:
                    check_cancelled()
                rss_repo.update_rss_subscription(sub_id, {"last_refreshed_at": db.now()}, connection=conn)
                if self.feed_failure_id:
                    db.kv_set_conn(conn, rss_repo.feed_failure_key(sub_id), self.feed_failure_id)
                elif not failed_sources:
                    rss_repo.clear_rss_alert(conn, sub_id, feed=True)
                if check_cancelled is not None:
                    check_cancelled()
            logger.info(
                "RSS 刷新 sub#%s: 拉取 %s 新增 %s 排除 %s 库内 %s 语义重复 %s 失败源 %s",
                sub_id, total, new, skipped, library_skipped, semantic_duplicates, failed_sources,
            )
            result: dict[str, Any] = {"total": total, "new": new, "skipped": skipped}
            if media_tmdb_id:
                result.update({
                    "library_skipped": library_skipped,
                    "semantic_duplicates": semantic_duplicates,
                    "identity_unresolved": identity_unresolved,
                })
                if media_binding_bypassed:
                    result.update({
                        "media_binding_bypassed": True,
                        "binding_bypass_reason": binding_bypass_reason,
                        "mixed_feed_bypassed": mixed_feed_bypassed,
                        "detected_series_count": len(series_keys),
                        "unresolved_series_count": unresolved_series_count,
                    })
            if skip_existing:
                result["library_check"] = library_check
            if failed_sources:
                result.update({"partial": True, "failed_sources": failed_sources})
            return result
        finally:
            try:
                self.close()
            finally:
                _release_rss_refresh(sub_id)

    # ===== 下载联动 =====
    @staticmethod
    def _torrent_infohash(value: str) -> str:
        direct = magnet_infohash(value)
        if direct:
            return direct.lower()
        from app.modules.download_dispatcher import http_torrent_infohash_hint

        return http_torrent_infohash_hint(value)

    @staticmethod
    def _entry_value(entry, key: str, default=""):
        """读取 dict/sqlite.Row 的可选字段。"""
        try:
            value = entry[key]
        except (IndexError, KeyError, TypeError):
            return default
        return default if value is None else value

    @staticmethod
    def _entry_torrent_url(entry) -> str:
        try:
            payload = json.loads(entry["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        return str(payload.get("torrent_url") or payload.get("link") or "").strip() if isinstance(payload, dict) else ""

    @classmethod
    def _download_input(cls, entry, torrent_url: str):
        """把 RSS 条目转换为统一下载输入，并保留可验证的 BT 身份提示。"""
        from app.modules.download_dispatcher import (
            DownloadInput,
            normalize_download_url,
        )

        item = normalize_download_url(torrent_url)
        title = str(entry["title"] or item.title or "RSS 下载任务").strip()
        identity_hint = ""
        # 某些 RSS 只提供 HTTP .torrent 地址，但路径本身带标准 BTIH。
        # 保留原 URL 让后端取得 tracker/passkey，同时将 BTIH 用于统一幂等
        # 与 qB API 后续任务匹配；magnet/torrent 本身已有经过解析的身份。
        if item.kind == "http":
            infohash = cls._torrent_infohash(torrent_url)
            if infohash:
                identity_hint = f"btih:{infohash}"
        try:
            payload = json.loads(cls._entry_value(entry, "payload", "{}") or "{}")
        except (TypeError, ValueError):
            payload = {}
        return DownloadInput(
            kind=item.kind,
            title=title,
            source_value=item.source_value,
            torrent_data=item.torrent_data,
            identity_hint=identity_hint,
            content_type=str(payload.get("content_type") or "") if isinstance(payload, dict) else "",
        )

    @staticmethod
    def _backend_failure(method: str, submission: dict) -> tuple[str, bool, bool]:
        """从统一分发内部结果提取 RSS 所需的稳定失败分类。"""
        summary = submission.get("summary") or {}
        dispatch = submission.get("dispatch") or {}
        backend = (dispatch.get("results") or {}).get(method) or {}
        review_required = bool(
            summary.get("status") == "manual_review"
            or summary.get("review_required")
            or dispatch.get("review_required")
            or dispatch.get("outcome_unknown")
        )
        if method == "qb":
            code = str(backend.get("failure_code") or "").strip().lower()
            if review_required:
                return "qb_outcome_unknown", False, True
            return code or "qb_rejected", bool(backend.get("retryable")), False
        if review_required:
            return "guangya_outcome_unknown", False, True
        # 只允许明确的提交前失败重试；带任务回执或部分/未知提交必须人工核对。
        if backend.get("task_id") or backend.get("task_ids") or backend.get("partial_success") or backend.get("outcome_unknown"):
            return "guangya_outcome_unknown", False, True
        code = str(backend.get("failure_code") or "")
        safe_codes = {"guangya_manifest_unavailable", "guangya_unavailable", "guangya_rate_limited"}
        if code in safe_codes:
            return code, bool(backend.get("retryable")), False
        return (code if code in {"guangya_auth_failed", "guangya_credentials_changed"} else "guangya_submit_failed"), False, False

    def _download_entry(
        self,
        entry,
        *,
        submitted_at: str | None = None,
        qb_runtime_config: dict | None = None,
        auto_guard: Callable[[sqlite3.Connection | None, sqlite3.Row | None], bool] | None = None,
        guangya_credential_generation: int | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ) -> dict:
        """将单条 RSS 下载统一接入 download_request / DownloadTracker。"""
        if not entry:
            return {"error": "条目不存在", "ok": False}

        def check_submission_cancelled() -> None:
            if check_cancelled is not None:
                check_cancelled()
            if auto_guard is not None and not auto_guard(None, None):
                raise _RSSAutoDeliveryCancelled

        if auto_guard is not None:
            try:
                check_submission_cancelled()
            except _RSSAutoDeliveryCancelled:
                return {"ok": False, "cancelled": True, "error": RSS_REFRESH_CONFLICT_ERROR}

        entry_id = int(entry["id"])
        if entry["status"] == "downloaded" or bool(entry["processed"]):
            # 同资源批量操作前一项可能已创建 successor；不能用批次旧失败视图回写。
            entry = rss_repo.get_rss_entry(entry_id)
            if entry is None:
                return {"error": "条目不存在", "ok": False}
        runtime = qb_runtime_config if isinstance(qb_runtime_config, dict) else None
        # 确认入口沿用冻结快照；其余入口在本次提交读取同一份 RSS 全局默认值。
        defaults = runtime if runtime is not None else rss_download_defaults()
        # 已绑定的失败恢复沿原目标与内容身份，不因订阅配置 / feed URL 变化改投。
        method = str(self._entry_value(entry, "download_backend", "") or entry["download_method"]
                     or defaults.get("default_method") or "qb").strip().lower()
        delivery = rss_entry_delivery(entry)
        if method not in {"qb", "guangya"}:
            method = "qb"
        try:
            payload = json.loads(entry["payload"] or "{}")
        except (TypeError, ValueError):
            payload = None
        torrent_url = (
            str(payload.get("torrent_url") or payload.get("link") or "").strip()
            if isinstance(payload, dict) else ""
        )
        infohash = self._torrent_infohash(torrent_url) if torrent_url else ""
        from app.modules.download_dispatcher import (
            download_resubmit_capabilities, public_dispatch_summary,
            resubmit_download_request,
        )

        linked_key = str(self._entry_value(entry, "download_request_key", "") or "")
        retry_source = download_requests_repo.get_download_request(delivery["request_id"]) if delivery["request_id"] else None
        if (linked_key and method == "qb" and retry_source is not None and rss_retry_source_is_safe(retry_source, method)
                and download_requests_repo.rss_qb_save_path_is_missing(retry_source)):
            return {"ok": False, "existing": True, "method": method, "request_id": delivery["request_id"],
                    "status": delivery["status"], "retry_reason": "qb_save_path_unknown",
                    "error": download_requests_repo.RSS_QB_SAVE_PATH_UNKNOWN}
        # 先复用下载中心的准入判断，再重开历史回执。配置/规则拒绝不等于
        # 后端提交失败，不得覆盖原受理记录或让用户丢失再次重试的入口。
        if delivery["retryable"] and auto_guard is None and submitted_at is None:
            capability = download_resubmit_capabilities(retry_source, qb_runtime_config=runtime)[method] if retry_source else {}
            if not capability.get("enabled"):
                return {"ok": False, "existing": True, "method": method,
                        "request_id": delivery["request_id"], "status": delivery["status"],
                        "error": capability.get("reason") or "原下载请求不存在"}
            if rss_repo.update_rss_entries_processed([entry_id], False):
                entry = rss_repo.get_rss_entry(entry_id)
        if entry["status"] == "downloaded" or bool(entry["processed"]):
            if entry["status"] == "downloaded" and (delivery["failed"] or delivery["review_required"]):
                return {
                    "ok": False, "existing": True, "method": method, "status": delivery["status"],
                    "request_id": delivery["request_id"], "review_required": delivery["review_required"],
                    "error": delivery["error"] or "关联下载失败或结果待核验，请在下载中心处理",
                }
            else:
                skipped = entry["status"] != "downloaded"
                unverified = method == "qb" and retry_source is not None and not retry_source["qb_task_id"]
                return {
                    "ok": True,
                    "method": method,
                    "status": "skipped" if skipped else "downloaded",
                    "existing": True,
                    "infohash": infohash,
                    "already_processed": True,
                    **({"skip_reason": str(self._entry_value(entry, "skip_reason", "") or "")}
                       if skipped else {"request_id": delivery["request_id"], "unverified": unverified}),
                }
        # 领取核对条目身份。下载中心在准备资源和提交后端时继续核对订阅。
        admission: dict[str, Any] = {}
        claimed = submitted_at is not None or rss_repo.claim_rss_entry(entry_id, admission=admission, auto_guard=auto_guard)
        if admission.get("retry_reason") == "auto_binding_changed":
            if check_cancelled is not None:
                check_cancelled()
            return {"ok": False, "cancelled": True, "error": RSS_REFRESH_CONFLICT_ERROR}

        def record_preparation_failure(code: str, retryable: bool, claim_at: str) -> bool:
            if auto_guard is None:
                return rss_repo.record_rss_entry_failure(entry_id, code, retryable)
            # 规则变更与旧领取的结算共用一次 SQLite 写事务；只处理确定未提交的领取。
            with db.get_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if not auto_guard(conn, None):
                    release_unsubmitted_rss_entries(
                        [entry], submitted_at=claim_at, automatic=True, connection=conn,
                    )
                    return False
                return rss_repo.record_rss_entry_failure(
                    entry_id, code, retryable, expected_submitted_at=claim_at, connection=conn,
                )

        if not torrent_url and not linked_key:
            code, message = ("missing_torrent_url", "条目无种子链接") if isinstance(payload, dict) else ("invalid_payload", "条目数据无效")
            if claimed and not record_preparation_failure(code, False, submitted_at or admission["submitted_at"]):
                return {"ok": False, "cancelled": True, "error": RSS_REFRESH_CONFLICT_ERROR}
            return {"error": message, "ok": False, "method": method}
        if not claimed:
            if admission.get("retry_reason") == "submitting":
                return {"ok": False, "pending": True, "status": "submitting",
                        "method": method, "infohash": infohash}
            rejected = {"error": _rss_retry_rejection_error(admission), "ok": False, "method": method,
                        **{key: admission.get(key) for key in (
                        "failure_code", "retry_reason", "retry_after", "retry_at",
                    )}}
            if admission.get("retry_reason") == "review_required" and delivery["review_required"]:
                rejected.update(review_required=True, request_id=delivery["request_id"])
            return rejected

        submitted_at = submitted_at or admission["submitted_at"]
        request_id = 0
        stage = "submit"

        try:
            submission_options: dict[str, Any] = {
                "qb_category": str(defaults.get("category") or ""),
                "qb_runtime_config": runtime,
            }
            if guangya_credential_generation is not None:
                submission_options["guangya_credential_generation"] = guangya_credential_generation
            if auto_guard is not None or check_cancelled is not None:
                submission_options["check_cancelled"] = check_submission_cancelled
            from app.indexers.downloads import submit_download_input
            if linked_key:
                from app.repositories.rss import bind_rss_entry_download

                if retry_source is None:
                    raise ValueError("原下载请求不存在")
                bind_rss_entry_download(entry_id, linked_key, method, automatic=auto_guard is not None)
                if not rss_retry_source_is_safe(retry_source, method):
                    current = rss_repo.get_rss_entry(entry_id)
                    assert current is not None
                    if current["status"] == "downloaded":
                        return {"ok": True, "existing": True, "method": method,
                                "status": "downloaded", "request_id": int(retry_source["id"])}
                    code = "qb_outcome_unknown" if method == "qb" else "guangya_outcome_unknown"
                    rss_repo.record_rss_entry_failure(entry_id, code, False, request_id=int(retry_source["id"]))
                    return {"ok": False, "method": method, "review_required": True,
                            "request_id": int(retry_source["id"]),
                            "error": "原下载仍在处理或结果待核验，请在下载中心处理"}
                # 重提读取原请求源与已验证身份，最终写事务再次执行 RSS 安全栅栏。
                dispatch = resubmit_download_request(
                    int(retry_source["id"]), method,
                    origin=f"rss:{int(entry['rss_item_id'])}",
                    **submission_options,
                    rss_item_id=int(entry["rss_item_id"]),
                    log_path=_safe_download_source_marker(str(retry_source["source_value"] or "")),
                )
                submission: dict[str, Any] = {
                    "request_id": int(dispatch.get("request_id") or retry_source["id"]),
                    "summary": public_dispatch_summary(dispatch),
                    "dispatch": dispatch,
                }
            else:
                stage = "normalize"
                item = self._download_input(entry, torrent_url)
                stage = "submit"
                submission = submit_download_input(
                    item,
                    method,
                    origin=f"rss:{int(entry['rss_item_id'])}",
                    qb_save_path=str(self._entry_value(entry, "qb_save_path", "") or "") or None,
                    gy_target_dir=str(self._entry_value(entry, "gy_target_dir", "") or ""),
                    gy_target_name=str(
                        self._entry_value(entry, "gy_target_dir_name", "") or ""
                    ),
                    **submission_options,
                    qb_task_id_hint=infohash if method == "qb" else "",
                    rss_item_id=int(entry["rss_item_id"]),
                    rss_entry_id=entry_id,
                    automatic_rss=auto_guard is not None,
                    log_path=_safe_download_source_marker(torrent_url),
                )
            request_id = int(submission.get("request_id") or 0)
        except asyncio.CancelledError as exc:
            if auto_guard is not None:
                release_unsubmitted_rss_entries([entry], submitted_at=submitted_at, automatic=True)
            if not isinstance(exc, _RSSAutoDeliveryCancelled):
                raise
            return {"ok": False, "cancelled": True, "error": RSS_REFRESH_CONFLICT_ERROR}
        except RSSMediaAlreadyClaimedError as exc:
            return {"ok": True, "existing": True, "method": method, "status": "skipped",
                    "already_processed": True, "skip_reason": str(exc)}
        except RSSMediaDownloadInFlight as exc:
            return {"ok": False, "pending": True, "status": "pending", "method": method,
                    "request_id": exc.request_id, "error": str(exc)}
        except RSSEntryStateChangedError:
            logger.warning("RSS 提交状态冲突 entry_id=%s method=%s stage=bind", entry_id, method)
            return {"ok": False, "method": method, "status": "conflict",
                    "error": "RSS 条目状态已变化，请刷新后重试"}
        except Exception as exc:
            retryable = False
            review_required = False
            if isinstance(exc, TorrentPreparationError):
                stage = exc.stage
                failure_code, error, retryable = exc.failure_code, str(exc), exc.retryable
            elif stage == "normalize" and isinstance(exc, ValueError):
                failure_code, error = "invalid_payload", "RSS 下载链接格式无效"
            else:
                # submit 可能已经发生副作用；普通 ValueError 也不能冒充提交前坏链接。
                failure_code = "guangya_outcome_unknown" if method == "guangya" else "qb_outcome_unknown"
                error = "提交结果待核对，请先检查下载器状态，勿直接重复提交"
                review_required = True
            if review_required:
                rss_repo.record_rss_entry_failure(entry_id, failure_code, False)
            elif not record_preparation_failure(failure_code, retryable, submitted_at):
                return {"ok": False, "cancelled": True, "error": RSS_REFRESH_CONFLICT_ERROR}
            logger.warning(
                "RSS 下载失败 entry_id=%s method=%s stage=%s code=%s type=%s cause=%s http_status=%s",
                entry_id, method, stage, failure_code, type(exc).__name__,
                type(exc.__cause__).__name__ if exc.__cause__ is not None else "-",
                (exc.http_status or "-") if isinstance(exc, TorrentPreparationError) else "-",
            )
            download_requests_repo.add_download_log(
                source=method,
                title=entry["title"],
                path=_safe_download_source_marker(torrent_url),
                rss_item_id=int(entry["rss_item_id"]),
                request_id=request_id or None,
                status="failed",
                error=error,
            )
            return {
                "ok": False,
                "method": method,
                "status": "failed",
                "existing": False,
                "unverified": False,
                "infohash": infohash,
                "error": error,
                "failure_code": failure_code,
                "retryable": retryable,
                "review_required": review_required,
                "request_id": request_id,
            }

        return self._settle_submission(
            entry, method, submission, request_id=request_id, submitted_at=submitted_at, infohash=infohash,
            torrent_url=torrent_url, retry_source=retry_source if linked_key else None,
        )

    def _settle_submission(
        self, entry, method: str, submission: dict, *, request_id: int, submitted_at: str,
        infohash: str, torrent_url: str, retry_source,
    ) -> dict:
        """按下载中心实际受理记录结算，保留原单和重提单的归属。"""
        entry_id = int(entry["id"])
        summary = submission.get("summary") or {}
        dispatch = submission.get("dispatch") or {}
        current_entry = rss_repo.get_rss_entry(entry_id)
        if (request_id and retry_source is None and current_entry is not None
                and current_entry["status"] == "submitting" and current_entry["download_request_id"] != request_id):
            rss_repo.reconcile_rss_submission(entry_id, request_id, method, submitted_at=submitted_at)
            current_entry = rss_repo.get_rss_entry(entry_id)
        if (summary.get("duplicate") and retry_source is not None
                and (current_entry is None or current_entry["download_request_id"] != request_id)):
            # 未接管的 canonical 冲突按原 owner 收尾；并发 successor 由仓储 owner 检查保护。
            request_id = int(retry_source["id"])
        current_request = download_requests_repo.get_download_request(request_id) if request_id else None
        existing = bool(summary.get("duplicate") and current_entry is not None
                        and current_entry["status"] == "downloaded")
        backend_field = "qb_status" if method == "qb" else "gy_status"
        if (summary.get("duplicate") and current_entry is not None
                and current_entry["download_request_id"] == request_id and current_request is not None
                and current_request[backend_field] == "submitting"):
            return {"ok": False, "pending": True, "status": "submitting", "method": method,
                    "request_id": request_id, "infohash": infohash}
        ok = str(summary.get("status") or "") in {"submitted", "partial"} or existing
        backend = (dispatch.get("results") or {}).get(method) or {}
        task_id = str(backend.get("task_id") or "")
        if not task_id and current_request is not None and method == "qb":
            task_id = str(current_request["qb_task_id"] or "")
        unverified = (method == "qb" and ok and not task_id)
        error = str(summary.get("error") or "")
        review_required = False
        if ok:
            if summary.get("duplicate"):
                download_requests_repo.add_download_log(
                    source=method,
                    title=entry["title"],
                    path=_safe_download_source_marker(torrent_url),
                    rss_item_id=int(entry["rss_item_id"]),
                    request_id=request_id or None,
                    status="existing",
                    backend_task_id=str(current_request["qb_task_id" if method == "qb" else "gy_task_id"] or "")
                    if current_request is not None else infohash,
                )
        else:
            failure_code, retryable, review_required = self._backend_failure(method, submission)
            if current_request is not None and download_requests_repo.download_request_review_stages(
                current_request, target=method,
            ):
                failure_code = f"{method}_outcome_unknown"
                retryable = False
                review_required = True
            rss_repo.record_rss_entry_failure(entry_id, failure_code, retryable, request_id=request_id)
            if review_required:
                error = "提交结果待核对，请先检查下载器状态，勿直接重复提交"
            elif not error:
                error = "下载后端提交失败"

        result = {
            "ok": ok,
            "method": method,
            "status": "downloaded" if ok else "failed",
            "existing": existing,
            "unverified": unverified,
            "infohash": infohash,
            "request_id": request_id,
        }
        if not ok:
            result["error"] = error or "提交失败"
            if review_required:
                result["review_required"] = True
        return result

    def download(self, entry_id: int) -> dict:
        """下载单条条目并建立可持续跟踪的统一下载请求。"""
        return self._download_entry(rss_repo.get_rss_entry(entry_id))

    def download_many(
        self, entry_ids: list[int], *,
        auto_guard: Callable[[sqlite3.Connection | None, sqlite3.Row | None], bool] | None = None,
    ) -> dict:
        ids = list(dict.fromkeys(entry_ids))
        entries_by_id = rss_repo.get_rss_entries_by_ids(ids)
        entries = [entries_by_id.get(entry_id) for entry_id in ids]
        succeeded: list[dict] = []
        existing: list[dict] = []
        skipped: list[dict] = []
        unverified: list[dict] = []
        failed: list[dict] = []
        cancelled: list[dict] = []
        pending: list[dict] = []
        jobs = list(enumerate(zip(ids, entries, strict=True)))
        groups: dict[str, list[tuple[int, tuple[int, object]]]] = {}
        for position, job in jobs:
            _entry_id, entry = job
            torrent_url = self._entry_torrent_url(entry) if entry else ""
            if torrent_url and entry is not None:
                try:
                    from app.modules.download_dispatcher import request_keys

                    group_key = request_keys(
                        self._download_input(entry, torrent_url)
                    )[0]
                except (TypeError, ValueError):
                    group_key = f"invalid:{position}"
            else:
                group_key = f"missing:{position}"
            groups.setdefault(group_key, []).append((position, job))

        def submit_group(
            group: list[tuple[int, tuple[int, object]]],
        ) -> list[tuple[int, int, dict]]:
            # 相同资源保持顺序；不同资源最多四路提交。统一 request_key 在 DB
            # 内提供跨订阅、跨入口幂等，不再维护 RSS 专属下载后端 claim。
            return [
                (position, entry_id, self._download_entry(entry, auto_guard=auto_guard))
                for position, (entry_id, entry) in group
            ]

        grouped_jobs = list(groups.values())
        worker_count = min(4, len(grouped_jobs))
        if worker_count > 1:
            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="rss-download",
            ) as executor:
                grouped_outcomes = list(executor.map(submit_group, grouped_jobs))
        else:
            grouped_outcomes = [submit_group(group) for group in grouped_jobs]
        outcomes = sorted(
            (item for group in grouped_outcomes for item in group),
            key=lambda item: item[0],
        )

        for _position, entry_id, result in outcomes:
            item = {
                "id": entry_id,
                "method": result.get("method"),
                "infohash": result.get("infohash") or "",
                "request_id": int(result.get("request_id") or 0),
            }
            if result.get("cancelled"):
                cancelled.append(item)
            elif result.get("pending"):
                pending.append(item)
            elif result.get("status") == "skipped" and result.get("ok"):
                skipped.append({**item, "skip_reason": result.get("skip_reason") or ""})
            elif result.get("unverified") and result.get("ok"):
                unverified.append(item)
            elif result.get("existing") and result.get("ok"):
                existing.append(item)
            elif result.get("ok"):
                succeeded.append(item)
            else:
                failed_item = {
                    "id": entry_id,
                    "error": result.get("error") or "提交失败",
                }
                if result.get("review_required"):
                    failed_item["review_required"] = True
                failed.append(failed_item)
        outcome_unknown_count = sum(
            1 for item in failed if item.get("review_required")
        )
        return {
            "total": len(ids),
            **({"cancelled_count": len(cancelled)} if cancelled else {}),
            **({"pending": pending, "pending_count": len(pending)} if pending else {}),
            **({"skipped": skipped, "skipped_count": len(skipped)} if skipped else {}),
            "succeeded": succeeded,
            "existing": existing,
            "unverified": unverified,
            "failed": failed,
            "success_count": len(succeeded),
            "existing_count": len(existing),
            "unverified_count": len(unverified),
            "failure_count": len(failed),
            "outcome_unknown_count": outcome_unknown_count,
            "review_required": outcome_unknown_count > 0,
        }

    def submit_snapshot(
        self,
        expected_entries: list[dict],
        runtime_config: dict,
        *,
        claim,
        check_cancelled: Callable[[], None] | None = None,
        guangya_credential_generation: int | None = None,
    ) -> dict:
        """按已选定的 pending/retry 原子认领规则执行确认快照。"""
        requested = len(expected_entries)
        needs_qb = any(
            (str(row.get("download_backend") or row.get("download_method") or "").strip().lower()
             or runtime_config.get("default_method", "qb")) == "qb"
            for row in expected_entries
        )
        if not requested or (needs_qb and not str(runtime_config.get("url") or "").strip()):
            return {
                "ok": False, "conflict": True, "requested": requested,
                "claimed": 0, "submitted": 0, "failed": 0,
            }
        if check_cancelled:
            check_cancelled()
        submitted_at = datetime.now().isoformat(sep=" ", timespec="microseconds")
        claimed_rows = claim(
            expected_entries,
            default_method=str(runtime_config.get("default_method") or "qb"),
            submitted_at=submitted_at,
        )
        if len(claimed_rows) != requested:
            return {
                "ok": False, "conflict": True, "requested": requested,
                "claimed": 0, "submitted": 0, "failed": 0,
            }
        submitted = failed = outcome_unknown = pending = cancelled = 0
        for index, row in enumerate(claimed_rows):
            try:
                if check_cancelled:
                    check_cancelled()
                result = self._download_entry(
                    row, submitted_at=submitted_at, qb_runtime_config=runtime_config,
                    guangya_credential_generation=guangya_credential_generation,
                    check_cancelled=check_cancelled,
                )
            except asyncio.CancelledError:
                unstarted = claimed_rows[index:]
                release_unsubmitted_rss_entries(unstarted, submitted_at=submitted_at)
                cancelled = len(unstarted)
                break
            if result.get("pending"):
                pending += 1
            elif result.get("ok"):
                submitted += 1
            else:
                if result.get("retry_reason") == "qb_save_path_unknown":
                    release_unsubmitted_rss_entries([row], submitted_at=submitted_at)
                failed += 1
                outcome_unknown += bool(result.get("review_required"))
        return {
            "ok": failed == 0 and pending == 0 and cancelled == 0,
            **({"pending": pending} if pending else {}),
            "conflict": False,
            "requested": requested,
            "claimed": len(claimed_rows),
            "submitted": submitted,
            "failed": failed,
            **({"cancelled": cancelled} if cancelled else {}),
            **({"outcome_unknown": outcome_unknown} if outcome_unknown else {}),
        }

    def _held_auto_entries(self, entries: list[sqlite3.Row], method: str) -> set[int]:
        """明确等待同集订阅的资源不先写 submitting。其余仍在正式绑定时重新核对。"""
        from app.modules.download_dispatcher import request_keys

        held: set[int] = set()
        with db.get_conn() as conn:
            conn.execute("BEGIN")
            owners: dict[str, list[sqlite3.Row]] = {}
            for owner in download_requests_repo.list_media_download_owners(
                (row["media_key"] for row in entries), method, source="subscription", connection=conn,
            ):
                owners.setdefault(owner["media_key"], []).append(owner)
            for entry in entries:
                current = owners.get(entry["media_key"])
                if not current or entry["download_request_key"] or entry["download_backend"]:
                    continue
                try:
                    item = self._download_input(entry, self._entry_torrent_url(entry))
                    # 光鸭的 HTTP 种子读取后才有最终内容身份。
                    if method == "guangya" and item.kind == "http":
                        continue
                    key = request_keys(item)[0]
                except (TypeError, ValueError):
                    continue  # 无效输入由原下载流程记录失败原因。
                if rss_repo.subscription_hold(conn, current, key) is not None:
                    held.add(entry["id"])
        return held

    def auto_download(self, sub_id: int, *, expected_revision: str = "", scheduled: bool = False) -> dict:
        """刷新后分批下载符合当前订阅的 pending 条目。"""
        subscription = rss_repo.get_rss_subscription(sub_id)
        if subscription is None:
            return {"error": "订阅项不存在", "cancelled": True}
        if not subscription["enabled"] or subscription["action"] != "download":
            return {"error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True}
        revision = expected_revision or rss_subscription_refresh_revision(subscription)
        # 刷新核对完整版本，后续提交只核对本轮冻结的下载相关配置。
        auto_revision = rss_subscription_refresh_revision({**dict(subscription), "updated_at": ""})
        binding = (str(subscription["media_tmdb_id"]), int(subscription["media_default_season"]),
                   rss_repo.feed_keys(subscription["parser"], subscription["urls"]))

        def auto_guard(connection: sqlite3.Connection | None = None, entry: sqlite3.Row | None = None) -> bool:
            current = rss_repo.get_rss_subscription(sub_id, connection=connection)
            return current is not None and secrets.compare_digest(
                rss_subscription_refresh_revision({**dict(current), "updated_at": ""}), auto_revision,
            ) and (entry is None or rss_repo.rss_entry_matches_auto_binding(entry, *binding))

        refreshed = self.refresh(sub_id, expected_revision=revision, scheduled=scheduled)
        if refreshed.get("error"):
            return refreshed
        page = rss_repo.list_rss_entries(sub_id=sub_id, status="pending", order="received_desc")
        pending_total = page.total
        exclude = self._split_keywords(subscription["exclude_keywords"] or "")
        deadline = time.monotonic() + _RSS_AUTO_DOWNLOAD_DEADLINE_SECONDS
        result: dict[str, Any] = {
            "total": 0,
            "succeeded": [],
            "existing": [],
            "unverified": [],
            "failed": [],
            "success_count": 0,
            "existing_count": 0,
            "unverified_count": 0,
            "failure_count": 0,
            "outcome_unknown_count": 0,
            "review_required": False,
        }
        processed = filtered = charged = 0
        pending: int = 0
        skipped: int = 0
        while True:
            excluded_ids = {row["id"] for row in page.items if exclude and self._excluded(row["title"], exclude)}
            with db.get_conn() as conn:
                # 过滤与订阅版本共用 writer 顺序。网络请求均在事务提交之后。
                if excluded_ids:
                    conn.execute("BEGIN IMMEDIATE")
                if not auto_guard(conn):
                    if not processed:
                        return {"refresh": refreshed, "error": RSS_REFRESH_CONFLICT_ERROR, "conflict": True}
                    break
                filtered += rss_repo.skip_pending_rss_entries(conn, excluded_ids)
            candidates = [row for row in page.items if row["id"] not in excluded_ids
                          and rss_repo.rss_entry_matches_auto_binding(row, *binding)]
            held = self._held_auto_entries(
                candidates, subscription["download_method"] or rss_download_defaults()["default_method"],
            ) if binding[0] else set()
            ids = [row["id"] for row in candidates]
            offset = 0
            while offset < len(ids) and charged < _RSS_AUTO_DOWNLOAD_MAX_ENTRIES:
                if time.monotonic() >= deadline or not auto_guard():
                    break
                size = min(_RSS_DOWNLOAD_BATCH_SIZE, _RSS_AUTO_DOWNLOAD_MAX_ENTRIES - charged)
                selected = ids[offset:offset + size]
                offset += len(selected)
                waiting = held.intersection(selected)
                pending += len(waiting)
                processed += len(waiting)
                selected = [entry_id for entry_id in selected if entry_id not in waiting]
                if not selected:
                    continue
                batch = self.download_many(selected, auto_guard=auto_guard)
                visited = len(selected) - int(batch.get("cancelled_count") or 0)
                blocked = int(batch.get("pending_count") or 0)
                # 等待已有请求的条目仍留在 RSS，给当前可接纳的旧条目让出额度。
                processed += visited
                charged += visited - blocked
                pending += blocked
                skipped += int(batch.get("skipped_count") or 0)
                for key in ("succeeded", "existing", "unverified", "failed"):
                    result[key].extend(batch.get(key) or [])
                for key in ("total", "success_count", "existing_count", "unverified_count",
                            "failure_count", "outcome_unknown_count"):
                    result[key] += max(0, int(batch.get(key) or 0))
                result["review_required"] = bool(result["review_required"]) or bool(batch.get("review_required"))
            if (len(page.items) >= page.total or not page.items or charged >= _RSS_AUTO_DOWNLOAD_MAX_ENTRIES
                    or time.monotonic() >= deadline or not auto_guard()):
                break
            page = rss_repo.list_rss_entries(sub_id=sub_id, status="pending", order="received_desc",
                                             before_id=page.items[-1]["id"])
        outcome_unknown_count = max(
            0, int(result.get("outcome_unknown_count") or 0)
        )
        return {
            "refresh": refreshed,
            # 有已开始的提交时必须保留真实失败/未知结果摘要，不能用 conflict
            # 抢占 scheduler 的人工核验告警分支。未开始任何提交才是整轮冲突。
            **({"cancelled": True, "conflict": processed == 0} if not auto_guard() else {}),
            "downloaded": result["success_count"],
            **({"pending": pending} if pending else {}),
            **({"skipped": skipped} if skipped else {}),
            "existing": result["existing_count"],
            "unverified": result["unverified_count"],
            "failed": result["failure_count"],
            "failure_details": result["failed"],
            "outcome_unknown_count": outcome_unknown_count,
            "review_required": bool(result.get("review_required"))
            or outcome_unknown_count > 0,
            "filtered": filtered,
            "deferred": max(0, pending_total - filtered - processed),
        }

    # ===== 工具 =====
    @staticmethod
    def _split_keywords(raw: str) -> list[str]:
        if not raw:
            return []
        return [k.strip() for k in re.split(r"[,，\s]+", raw) if k.strip()]

    @staticmethod
    def _excluded(title: str, keywords: list[str]) -> bool:
        t = title.lower()
        return any(k.lower() in t for k in keywords)
