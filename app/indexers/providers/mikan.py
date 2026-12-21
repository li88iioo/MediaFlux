from __future__ import annotations

import asyncio
import html
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup

from app.clients.http import HttpInvalidResponse, HttpSecurityError

from ..config import MIKAN_MIRROR_URL, MIKAN_URL
from ..errors import IndexerChallengeRequired, IndexerRateLimited, IndexerTimeout, IndexerUnavailable
from ..models import (
    IndexerCapabilities,
    IndexerItem,
    IndexerPage,
    IndexerProviderError,
    IndexerSearchRequest,
    ResolvedDownload,
)
from .base import (
    DirectResultAdapter,
    fixed_host_join,
    magnet_infohash,
    parse_size_bytes,
    require_html_response,
)

_MIKAN_DATE_FORMATS = (
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d",
    "%Y-%m-%d",
)
_EMPTY_SEARCH_NOTICES = {
    "找不到对应结果",
    "没有搜索结果",
    "没有找到结果",
    "没有找到相关结果",
    "没有结果",
    "无搜索结果",
    "无结果",
    "no result",
    "no results",
    "no results found",
}


class MikanAdapter(DirectResultAdapter):
    site_id = "mikan"
    site_name = "Mikan"
    base_url = MIKAN_URL
    mirror_base_urls: tuple[str, ...] = (MIKAN_MIRROR_URL,)
    default_enabled = True
    capabilities = IndexerCapabilities(pagination_supported=False, download_kinds=("magnet", "torrent"))

    def __init__(
        self,
        *,
        http,
        mirror_base_urls: tuple[str, ...] | None = None,
        endpoint_timeout_seconds: float = 10,
    ):
        self.http = http
        self.mirror_base_urls = tuple(
            dict.fromkeys(self.mirror_base_urls if mirror_base_urls is None else mirror_base_urls)
        )
        self._host_bases = tuple(dict.fromkeys((self.base_url, *self.mirror_base_urls)))
        self.endpoint_timeout_seconds = max(0.1, float(endpoint_timeout_seconds))

    def search_timeout_overhead_seconds(self) -> float:
        # 保留主站完整读取预算，备用端点另获同等预算，仍逐个串行回落。
        return self.endpoint_timeout_seconds * (len(self._host_bases) - 1)

    async def search(self, request: IndexerSearchRequest) -> IndexerPage:
        if request.page > 1:
            return IndexerPage(items=[], page=request.page, has_more=False, pagination_supported=False)
        last_error: HttpInvalidResponse | IndexerRateLimited | IndexerTimeout | IndexerUnavailable | None = None
        for base_url in self._host_bases:
            try:
                return await asyncio.wait_for(
                    self._search_base(base_url, request), timeout=self.endpoint_timeout_seconds,
                )
            except (asyncio.TimeoutError, httpx.TimeoutException):
                last_error = IndexerTimeout(f"Mikan endpoint timed out: {base_url}")
            except httpx.TransportError:
                last_error = IndexerUnavailable(f"Mikan endpoint connection failed: {base_url}")
            except (HttpInvalidResponse, IndexerRateLimited, IndexerUnavailable) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def resolve(self, stored_result: IndexerItem) -> ResolvedDownload:
        if stored_result.site_id != self.site_id:
            raise HttpSecurityError("result provider mismatch")
        if stored_result.magnet and magnet_infohash(stored_result.magnet):
            return ResolvedDownload(kind="magnet", value=stored_result.magnet)
        if stored_result.torrent_url:
            return ResolvedDownload(kind="torrent", value=self._join_known_host(stored_result.torrent_url))
        raise HttpInvalidResponse("result has no downloadable candidate")

    async def _search_base(self, base_url: str, request: IndexerSearchRequest) -> IndexerPage:
        response = await self.http.get(
            fixed_host_join(base_url, "/Home/Search"),
            params={"searchstr": request.query},
            headers={"Referer": base_url},
        )
        if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
            raise IndexerChallengeRequired("Mikan returned a verification challenge")
        status = response.status_code
        if status not in (200, 403, 503):
            self._validate_status(status)
        try:
            require_html_response(response)
        except HttpInvalidResponse:
            # 非 HTML 响应沿用 HTTP 状态的错误类型。
            self._validate_status(status)
            raise

        soup = BeautifulSoup(response.body, "lxml")
        rows = soup.select("tr.js-search-results-row")
        title = soup.title.get_text(" ", strip=True).lower().rstrip(".…") if soup.title else ""
        text = (soup.body or soup).get_text(" ", strip=True).lower() if not rows else ""
        if not rows and (
            title in {"access denied", "attention required! | cloudflare", "sorry, you have been blocked"}
            or (
                title == "just a moment"
                and (
                    "verify you are human" in text
                    or "performing security verification" in text
                    or b"/cdn-cgi/challenge-platform/" in response.body
                )
            )
        ):
            raise IndexerChallengeRequired("Mikan returned a verification or access block page")

        self._validate_status(status)
        response_base_url = self._base_for_url(response.url)
        if not rows and not (
            (
                title == "mikan project - 搜索结果"
                and soup.select_one('form[action="/Home/Search"] input[name="searchstr"]')
            )
            or text.rstrip(".。!！") in _EMPTY_SEARCH_NOTICES
        ):
            raise HttpInvalidResponse("Mikan search page structure is invalid")

        items: list[IndexerItem] = []
        for row in rows:
            item = self._parse_row(row, base_url=response_base_url)
            if item is not None:
                items.append(item)
        errors = ()
        if len(items) != len(rows):
            error = HttpInvalidResponse("Mikan search response contained unreadable resource rows")
            if not items:
                raise error  # 由原端点回落逻辑尝试镜像。
            errors = (IndexerProviderError(self.site_id, error.code, error.public_message),)
        return IndexerPage(items=items, page=1, has_more=False, pagination_supported=False,
                           errors=errors, complete=not errors)

    def _parse_row(self, row, *, base_url: str) -> IndexerItem | None:
        title_anchor = row.select_one('a.magnet-link-wrap[href]') or row.select_one(
            'a[href*="/Home/Episode/"]'
        )
        if title_anchor is None:
            title_anchor = next(
                (
                    anchor
                    for anchor in row.find_all("a", href=True)
                    if not str(anchor.get("href") or "").lower().startswith("magnet:?")
                    and "/download/" not in str(anchor.get("href") or "").lower()
                ),
                None,
            )
        if title_anchor is None:
            return None
        title = title_anchor.get_text(" ", strip=True)
        if not title:
            return None

        magnet = None
        magnet_nodes = [
            row.select_one("[data-magnet]"),
            row.select_one("[data-clipboard-text]"),
            row.select_one('a[href^="magnet:?"]'),
        ]
        for node in magnet_nodes:
            if node is None:
                continue
            candidate = html.unescape(
                str(
                    node.get("data-magnet")
                    or node.get("data-clipboard-text")
                    or node.get("href")
                    or ""
                ).strip()
            )
            if magnet_infohash(candidate):
                magnet = candidate
                break

        torrent_url = None
        torrent_anchor = row.select_one('a[href*="/Download/"][href]')
        if torrent_anchor is not None:
            try:
                torrent_url = self._join_known_host(
                    torrent_anchor.get("href") or "",
                    relative_base_url=base_url,
                )
            except HttpSecurityError:
                torrent_url = None

        kinds = tuple(kind for kind, value in (("magnet", magnet), ("torrent", torrent_url)) if value)
        if not kinds:
            return None
        size_text, size_bytes = self._extract_size(row)
        try:
            detail_url = self._join_known_host(
                title_anchor.get("href") or "",
                relative_base_url=base_url,
            )
        except HttpSecurityError:
            return None
        return IndexerItem(
            site_id=self.site_id,
            site_name=self.site_name,
            title=title,
            detail_url=detail_url,
            size_text=size_text,
            size_bytes=size_bytes,
            published_at=self._extract_published_at(row),
            download_state="ready",
            download_kinds=kinds,
            magnet=magnet,
            torrent_url=torrent_url,
        )


    @staticmethod
    def _extract_size(row) -> tuple[str | None, int | None]:
        for cell in row.find_all("td"):
            value = cell.get_text(" ", strip=True)
            size_bytes = parse_size_bytes(value)
            if size_bytes is not None:
                return value, size_bytes
        return None, None

    @staticmethod
    def _extract_published_at(row) -> datetime | None:
        timestamp_node = row.select_one("[data-timestamp]")
        if timestamp_node is not None:
            try:
                return datetime.fromtimestamp(int(timestamp_node.get("data-timestamp") or ""), tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        for cell in row.find_all("td"):
            value = cell.get_text(" ", strip=True)
            for date_format in _MIKAN_DATE_FORMATS:
                try:
                    return datetime.strptime(value, date_format).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
        return None

    @staticmethod
    def _validate_status(status_code: int) -> None:
        if status_code == 429:
            raise IndexerRateLimited("Mikan returned HTTP 429")
        if status_code >= 500:
            raise IndexerUnavailable(f"Mikan returned HTTP {status_code}")
        if status_code != 200:
            raise HttpInvalidResponse(f"Mikan returned HTTP {status_code}")
