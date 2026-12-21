from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import time
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import httpx
import quickjs
from bs4 import BeautifulSoup

from app.clients.http import (
    HttpError,
    HttpInvalidResponse,
    HttpResponseTooLarge,
    HttpSecurityError,
)
from app.concurrency import CrossLoopAsyncLock

from ..errors import (
    KPKUANG_COPY_MESSAGE,
    KPKUANG_RESOURCE_CHALLENGE_MESSAGE,
    KPKUANG_RESOURCE_POSSIBLE_CHALLENGE_MESSAGE,
    KPKUANG_RESOURCE_RESTRICTED_MESSAGE,
    KPKUANG_RESOURCE_STRUCTURE_MESSAGE,
    KPKUANG_SEARCH_CHALLENGE_MESSAGE,
    KPKUANG_SEARCH_INCONCLUSIVE_MESSAGE,
    KPKUANG_SEARCH_POSSIBLE_CHALLENGE_MESSAGE,
    KPKUANG_SEARCH_RESTRICTED_MESSAGE,
    IndexerChallengeRequired,
    IndexerQueryRejected,
    IndexerRateLimited,
    IndexerTimeout,
    IndexerUnavailable,
)
from ..models import (
    IndexerCapabilities,
    IndexerItem,
    IndexerMediaSearchRequest,
    IndexerPage,
    IndexerProviderError,
    IndexerSearchRequest,
)
from ..ranking import candidate_sort_key, rank_item
from ..release import parse_indexer_release_position
from .base import (
    DirectResultAdapter,
    fixed_host_join,
    is_likely_challenge_page,
    magnet_infohash,
    parse_size_bytes,
    report_page,
)

# Base64 仅用于避免在源码中直写站点和接口地址，不提供保密性。
_CONFIG_B64 = (
    "eyJiYXNlX3VybCI6Imh0dHBzOi8vd3d3Lmtwa3Vhbmcub3JnLyIsImFwaV9zZWFyY2hfdXJsIjoiaHR0cHM6Ly9rcGRhdGEuZmxpeGZpZW5kLnRvcC9lc2VhcmNoL2luZGV4IiwiZGV0YWlsX3BhdGhfcHJlZml4IjoiL3ZvZGRldGFpbC8iLCJ2b2Rkb3duX3BhdGhfcHJlZml4IjoiL3ZvZGRvd24vIiwiY29weV9wYXRoIjoiL3RlbXBsYXRlL2twa3Vhbmdsb29wL2Fzc2V0cy9qcy9kb3dubG9hZC1saW5rcy5qcyJ9"
)
_CONFIG = json.loads(base64.b64decode(_CONFIG_B64, validate=True))
_BASE_URL = _CONFIG["base_url"]
_API_URL = _CONFIG["api_search_url"]
_BASE_HOST = urlsplit(_BASE_URL).hostname
KPKUANG_HOST_CONFIG = MappingProxyType({
    "base_url": _BASE_URL,
    "api_search_url": _API_URL,
    "allowed_hosts": frozenset({_BASE_HOST, urlsplit(_API_URL).hostname}),
    "detail_path_prefix": _CONFIG["detail_path_prefix"],
    "voddown_path_prefix": _CONFIG["voddown_path_prefix"],
    "copy_path": _CONFIG["copy_path"],
})

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_CANDIDATES = 3
_SEARCH_INTERVAL_SECONDS = 5.5
_STOP_CANDIDATE_ERRORS = (IndexerRateLimited, IndexerChallengeRequired, HttpSecurityError)
_ID = re.compile(r"^\d{1,12}$")


# 只执行已核对版本的公开复制按钮脚本。页面内容仅作参数，不提供宿主
# 函数、网络、文件或系统剪贴板；脚本改版后需重新核验。
_COPY_SCRIPT_SHA256 = "4397ae89e21bb2263f8f2a6f4a60b0525c20d2f0981b97edec49573435c20a9c"
_COPY_PATH = re.compile(re.escape(_CONFIG["copy_path"]) + r"(?:\?v=[0-9]{1,20})?")
_COPY_PAGE = """
const window = globalThis;
window.isSecureContext = true;
window.Kpkuangloop = {message() {}};
let onClick, copied;
const document = {addEventListener(type, listener) { if (type === "click") onClick = listener; }};
const navigator = {clipboard: {writeText(text) { copied = text; }}};
function readCopies(input) {
    return JSON.stringify(JSON.parse(input).map(value => {
        copied = "";
        const button = {dataset: {encryptedCopy: value}};
        onClick({target: {closest: selector => selector === "[data-encrypted-copy]" ? button : null}});
        return copied;
    }));
}
"""


def _copy_error() -> HttpInvalidResponse:
    return HttpInvalidResponse("KPkuang copy unavailable", public_message=KPKUANG_COPY_MESSAGE)


def _copy_values(script: str, values: list[str]) -> list[str]:
    context = quickjs.Context()
    context.set_memory_limit(32 * 1024 * 1024)
    context.set_time_limit(3)
    try:
        context.eval(_COPY_PAGE)
        context.eval(script)
        return json.loads(context.get("readCopies")(json.dumps(values)))
    except (quickjs.JSException, ValueError, TypeError, MemoryError) as exc:
        raise _copy_error() from exc


class KPkuangAdapter(DirectResultAdapter):
    site_id = "kpkuang"
    site_name = "看片狂人"
    base_url = _BASE_URL
    default_enabled = False
    capabilities = IndexerCapabilities(pagination_supported=False, download_kinds=("magnet",))

    def __init__(self, *, http):
        self.http = http
        self._copy_script: tuple[str, str] | None = None
        self._search_lock = CrossLoopAsyncLock()
        self._search_finished: float | None = None

    def search_timeout_overhead_seconds(self) -> float:
        return _SEARCH_INTERVAL_SECONDS

    async def search(self, request: IndexerSearchRequest) -> IndexerPage:
        if request.page > 1:
            return self._page(request, [])
        # 与站点搜索框一致：短词是输入限制，不是上游故障；由服务尝试下一别名。
        query = request.query.strip()
        if len(query) < 5 and len(re.findall(r"[\u4e00-\u9fa5]", query)) < 2:
            raise IndexerQueryRejected(
                "KPkuang requires two Chinese characters or five characters",
                public_message="该站点要求至少两个中文字符或总长度至少 5，请换用完整片名或别名",
            )
        # 实站偶发返回code=0/js空串，稍后同词却有资源；不能当成“无资源”。
        # 仅对这类可恢复响应补查一次，仍受service整轮时间预算约束。
        catalog = None
        for _ in range(2):
            async with self._search_lock:
                if self._search_finished is not None:
                    delay = _SEARCH_INTERVAL_SECONDS - (time.monotonic() - self._search_finished)
                    if delay > 0:
                        await asyncio.sleep(delay)
                try:
                    response = await self._get(
                        _API_URL,
                        params={"kw": request.query, "ts": int(time.time() * 1000), "callback": "cb"},
                        headers={"Referer": self.base_url},
                    )
                finally:
                    self._search_finished = time.monotonic()
            self._check_status(response)
            catalog = self._parse_candidates(self._body(response.body))
            if catalog is not None:
                break
        if catalog is None:
            raise IndexerUnavailable(
                "KPkuang returned an inconclusive search response",
                public_message=KPKUANG_SEARCH_INCONCLUSIVE_MESSAGE,
            )
        candidates, catalog_incomplete = catalog
        catalog_errors = self._provider_errors(
            [HttpInvalidResponse("KPkuang search results contained invalid candidates")] if catalog_incomplete else []
        )
        media = IndexerMediaSearchRequest.create(
            title=request.query,
            year=None,  # 目录年份取API字段，不能把数字片名误判为发行年份。
            media_type=request.media_type,
            sort_mode=request.sort_mode,
            season=request.season,
            episode=request.episode,
        )
        ranked = []
        for index, candidate in enumerate(candidates):
            title = str(candidate["title"])
            probe = rank_item(
                IndexerItem(site_id=self.site_id, site_name=self.site_name, title=title),
                media=media,
                fallback_query=request.query,
            )
            if not set(probe.match_reasons) & {"title_exact", "title_contains", "title_similar"}:
                continue
            ranked.append((index, candidate, probe))
        # 后续季的年份可能不同于剧集首播年；只有明确目标季证据才可越过年份筛选。
        season_matches = {
            index for index, candidate, probe in ranked
            if request.media_type != "movie" and request.season is not None and request.season > 1
            and {"season_match", "episode_exact", "episode_range"} & set(probe.match_reasons)
            and parse_indexer_release_position(str(candidate["title"]), media_title=request.query)["season"] == request.season
        }
        if request.year is not None:
            exact_year = any(entry[1]["year"] == request.year for entry in ranked)
            ranked = [
                entry for entry in ranked
                if entry[0] in season_matches or entry[1]["year"] == request.year
                or (not exact_year and entry[1]["year"] is None)
            ]
        ranked.sort(key=lambda entry: (
            entry[0] not in season_matches,
            "title_exact" not in entry[2].match_reasons,
            candidate_sort_key((0, entry[0], entry[2]), request.sort_mode),
        ))
        candidates = [entry[1] for entry in ranked]

        items: list[IndexerItem] = []
        errors: list[HttpError] = []
        successful_details = 0
        fatal_error: HttpError | None = None
        seen_hashes: set[str] = set()
        checked = 0
        for checked, candidate in enumerate(candidates[:_MAX_CANDIDATES], start=1):
            candidate_id = candidate["id"]
            detail_url = fixed_host_join(self.base_url, f"{_CONFIG['detail_path_prefix']}{candidate_id}.html")
            download_url = fixed_host_join(self.base_url, f"{_CONFIG['voddown_path_prefix']}{candidate_id}.html")
            try:
                detail = await self._fetch_page(detail_url, self.base_url)
                has_resources = await asyncio.to_thread(_has_download, detail, download_url)
                successful_details += 1
                if not has_resources:
                    continue
                new_items, incomplete = await self._resources(candidate_id, download_url, detail_url, seen_hashes)
                items.extend(new_items)
                if incomplete:
                    errors.append(_copy_error())
            except HttpError as exc:
                errors.append(exc)
                if isinstance(exc, _STOP_CANDIDATE_ERRORS):
                    fatal_error = exc
                    break
                continue

            if new_items:
                report_page(self.site_id, self._page(
                    request,
                    list(items),
                    errors=catalog_errors + self._provider_errors(errors),
                    complete=False,
                ))
                if request.episode is not None and any(
                    {"episode_exact", "episode_range"} & set(rank_item(item, media=media, fallback_query=request.query).match_reasons)
                    for item in new_items
                ):
                    break  # 先交付已取得的候选；后续别名超时也不能抹掉精确季集结果。

        if errors and successful_details == 0:
            raise fatal_error or errors[0]
        provider_errors = catalog_errors + self._provider_errors(errors)
        if fatal_error is None and checked < len(candidates):
            provider_errors += (IndexerProviderError(
                self.site_id, "coverage_limited",
                f"本轮仅检索 {checked}/{len(candidates)} 个作品候选，未检索部分仍未知；可细化片名、年份或季集",
            ),)
        return self._page(
            request,
            items,
            errors=provider_errors,
            complete=not provider_errors,
        )

    def _provider_errors(self, errors: list[HttpError]) -> tuple[IndexerProviderError, ...]:
        return tuple(IndexerProviderError(self.site_id, error.code, error.public_message) for error in errors)

    async def _get(self, url: str, **kwargs):
        try:
            return await self.http.get(url, **kwargs)
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise IndexerTimeout("KPkuang request timed out") from exc
        except HttpError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise IndexerUnavailable("KPkuang request failed") from exc

    @staticmethod
    def _check_status(response, *, checking_resources: bool = False) -> None:
        status = int(response.status_code)
        if str(response.headers.get("cf-mitigated") or "").lower() == "challenge":
            raise IndexerChallengeRequired(
                "KPkuang explicitly requires verification",
                public_message=(
                    KPKUANG_RESOURCE_CHALLENGE_MESSAGE if checking_resources else KPKUANG_SEARCH_CHALLENGE_MESSAGE
                ),
            )
        if status in {401, 403}:
            raise IndexerChallengeRequired(
                f"KPkuang access restricted (HTTP {status})",
                public_message=(
                    KPKUANG_RESOURCE_RESTRICTED_MESSAGE if checking_resources else KPKUANG_SEARCH_RESTRICTED_MESSAGE
                ),
            )
        if status == 429:
            raise IndexerRateLimited("KPkuang returned HTTP 429")
        if status == 404 or status >= 500:
            raise IndexerUnavailable(f"KPkuang returned HTTP {status}")
        if status != 200:
            raise HttpInvalidResponse(f"KPkuang returned HTTP {status}")

    @staticmethod
    def _body(body: bytes) -> bytes:
        if len(body) > MAX_RESPONSE_BYTES:
            raise HttpResponseTooLarge("KPkuang response exceeded the parsing limit")
        return body

    @staticmethod
    def _parse_candidates(body: bytes) -> tuple[list[dict[str, Any]], bool] | None:
        try:
            text = body.decode("utf-8-sig")
            wrapper = re.fullmatch(r"\s*cb\s*\((.*)\)\s*;?\s*", text, re.DOTALL)
            payload = json.loads(wrapper.group(1)) if wrapper else None
            if isinstance(payload, dict) and payload.get("code") == 0 and payload.get("js") == "":
                return None
            if not isinstance(payload, dict) or payload.get("code") != 1:
                raise ValueError("invalid JSONP payload")
            encoded = payload["js"]
            decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            values = json.loads(decoded.decode("utf-8-sig"))
        except (KeyError, TypeError, ValueError) as exc:
            if is_likely_challenge_page(body, usable_markers=("al-detail-hero", "al-download-page")):
                raise IndexerChallengeRequired(
                    "KPkuang search response showed possible verification markers",
                    public_message=KPKUANG_SEARCH_POSSIBLE_CHALLENGE_MESSAGE,
                ) from exc
            raise HttpInvalidResponse("KPkuang search response was malformed") from exc
        if not isinstance(values, list):
            raise HttpInvalidResponse("KPkuang search results were not a list")

        candidates = []
        for value in values:
            data = value.get("data") if isinstance(value, dict) else None
            candidate_id = str(value.get("id") or "").strip() if isinstance(value, dict) else ""
            if not isinstance(data, dict) or not _ID.fullmatch(candidate_id):
                continue
            title = html.unescape(str(data.get("vod_name") or "")).strip()
            if not title:
                continue
            try:
                year_value = data.get("vod_year")
                year = int(year_value) if year_value is not None else None
            except (TypeError, ValueError):
                year = None
            candidates.append({"id": candidate_id, "title": title, "year": year})
        if values and not candidates:
            raise HttpInvalidResponse("KPkuang search results contained no valid candidates")
        return candidates, len(candidates) != len(values)

    async def _fetch_page(self, url: str, referer: str) -> bytes:
        response = await self._get(url, headers={"Referer": referer})
        self._check_status(response, checking_resources=True)
        if response.url != url:
            raise HttpInvalidResponse("KPkuang response did not match its candidate")
        return self._body(response.body)

    async def _load_copy_script(self, path: str, referer: str) -> str:
        if self._copy_script and self._copy_script[0] == path:
            return self._copy_script[1]
        if not _COPY_PATH.fullmatch(path):
            raise _copy_error()
        body = await self._fetch_page(fixed_host_join(self.base_url, path), referer)
        if hashlib.sha256(body).hexdigest() != _COPY_SCRIPT_SHA256:
            raise _copy_error()
        script = body.decode("utf-8")
        self._copy_script = path, script
        return script

    async def _resources(
        self, candidate_id: str, download_url: str, detail_url: str, seen_hashes: set[str],
    ) -> tuple[list[IndexerItem], bool]:
        body = await self._fetch_page(download_url, detail_url)
        rows, script_path, incomplete = await asyncio.to_thread(_download_rows, body, candidate_id)
        if not rows:
            return [], incomplete
        script = await self._load_copy_script(script_path, download_url)
        links = await asyncio.to_thread(_copy_values, script, [value for _, _, value in rows])
        items = []
        for (title, group, _), link in zip(rows, links, strict=True):
            link = link.strip() if isinstance(link, str) else ""
            infohash = magnet_infohash(link) if link.lower().startswith("magnet:?") else None
            if not infohash:
                incomplete = True
            elif infohash not in seen_hashes:
                seen_hashes.add(infohash)
                items.append(self._item(title, group, detail_url, link))
        return items, incomplete

    def _item(self, title: str, group: str, detail_url: str, magnet: str) -> IndexerItem:
        size = re.search(r"\[\s*(\d+(?:\.\d+)?\s*[KMGTPE]?i?B)\s*\]", title, re.IGNORECASE)
        size_text = size.group(1).strip() if size else None
        return IndexerItem(
            site_id=self.site_id, site_name=self.site_name, title=title[:512],
            detail_url=detail_url, category=f"磁力资源 · {group}" if group else "磁力资源",
            size_text=size_text, size_bytes=parse_size_bytes(size_text),
            download_state="ready", download_kinds=("magnet",), magnet=magnet,
        )

    @staticmethod
    def _page(request, items, *, errors=(), complete=True):
        return IndexerPage(
            items=items, page=request.page, has_more=False,
            pagination_supported=False, errors=errors, complete=complete,
        )


def _page_content(body: bytes, selector: str):
    soup = BeautifulSoup(body, "lxml", from_encoding="utf-8")
    content = soup.select_one(selector)
    if content is not None:
        return soup, content
    if is_likely_challenge_page(body, usable_markers=("al-detail-hero", "al-download-page", "al-site")):
        raise IndexerChallengeRequired(
            "KPkuang page showed possible verification markers",
            public_message=KPKUANG_RESOURCE_POSSIBLE_CHALLENGE_MESSAGE,
        )
    raise HttpInvalidResponse("KPkuang page omitted main content", public_message=KPKUANG_RESOURCE_STRUCTURE_MESSAGE)


def _has_download(body: bytes, download_url: str) -> bool:
    _, hero = _page_content(body, "main#main-content .al-detail-hero")
    actions = hero.select_one(".al-detail-hero-actions")
    if not hero.select_one("h1") or actions is None:
        raise HttpInvalidResponse("KPkuang detail incomplete", public_message=KPKUANG_RESOURCE_STRUCTURE_MESSAGE)
    return any(str(a["href"]).strip() in (download_url, urlsplit(download_url).path)
               for a in actions.select("a[href]"))


def _download_rows(body: bytes, candidate_id: str) -> tuple[list[tuple[str, str, str]], str, bool]:
    soup, panel = _page_content(body, "main#main-content .al-download-page #al-download-resources")
    script = soup.select_one('script[src*="download-links.js"]')
    rows = []
    incomplete = False
    resource_path = re.compile(rf"/download/{candidate_id}-\d+-\d+-\d+\.html")
    groups = panel.select("section.al-download-group")
    if not groups and panel.get_text(strip=True):
        raise HttpInvalidResponse("KPkuang resource groups missing", public_message=KPKUANG_RESOURCE_STRUCTURE_MESSAGE)
    for group in groups:
        heading = group.find("h2")
        # 站点分类与发布名分开。字幕、画质筛选仍以实际标题为准。
        label = heading.get_text("|", strip=True).split("|")[0][:40] if heading else ""
        entries = group.find_all("article", class_="al-download-entry", recursive=False)
        if not entries and group.select_one('a[href^="/download/"], [data-encrypted-copy]'):
            raise HttpInvalidResponse("KPkuang entries missing", public_message=KPKUANG_RESOURCE_STRUCTURE_MESSAGE)
        for entry in entries:
            kind = entry.find(class_="al-download-kind")
            if kind is None:
                incomplete = True
                continue
            if kind.get_text(strip=True) != "磁力":
                continue
            anchor = entry.select_one(".al-download-entry-heading h3 a[href]")
            button = entry.select_one(".al-download-actions button[data-encrypted-copy]")
            value = str(button["data-encrypted-copy"]) if button else ""
            title = anchor.get_text(" ", strip=True) if anchor else ""
            if not (anchor and title and value and resource_path.fullmatch(str(anchor["href"]))):
                incomplete = True
                continue
            rows.append((title, label, value))
    return rows, str(script["src"]) if script else "", incomplete
