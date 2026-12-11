from __future__ import annotations

import asyncio
import html
import json
import re
import unicodedata
from itertools import islice
from urllib.parse import quote

import httpx

from app.clients.http import HttpError, HttpInvalidResponse, HttpResponse

from ..config import AIPAN_SEARCH_URL, AIPAN_URL
from ..errors import IndexerChallengeRequired, IndexerRateLimited, IndexerTimeout, IndexerUnavailable
from ..models import (
    IndexerCapabilities,
    IndexerItem,
    IndexerPage,
    IndexerProviderError,
    IndexerSearchRequest,
)
from .base import (
    DirectResultAdapter,
    fixed_host_join,
    is_likely_challenge_page,
    magnet_infohash,
    parse_size_bytes,
)

_MOVIE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_DETAIL_CANDIDATES = 3


class AipanAdapter(DirectResultAdapter):
    site_id = "aipan"
    site_name = "爱盼"
    base_url = AIPAN_URL
    search_url = AIPAN_SEARCH_URL
    default_enabled = True
    capabilities = IndexerCapabilities(pagination_supported=False, download_kinds=("magnet",))

    def __init__(self, *, http):
        self.http = http

    async def search(self, request: IndexerSearchRequest) -> IndexerPage:
        if request.page > 1:
            return self._page(request, [])

        response = await self._get(
            self.search_url,
            params={"q": request.query},
            headers={"Referer": self.base_url},
        )
        self._validate_response(response)
        payload = self._parse_json(response.body, "Aipan search")
        movies = payload.get("movies") if isinstance(payload, dict) else None
        if not isinstance(movies, list):
            raise HttpInvalidResponse("Aipan search response omitted movies")
        candidates: dict[str, str] = {}
        for movie in movies:
            if not isinstance(movie, dict):
                continue
            movie_id = str(movie.get("id") or "").strip()
            title = str(movie.get("title") or "").strip()
            if _MOVIE_ID.fullmatch(movie_id) and title:
                candidates.setdefault(movie_id, title)
        if movies and not candidates:
            raise HttpInvalidResponse("Aipan search response contained no valid movie candidates")

        selected = list(islice(candidates.items(), _MAX_DETAIL_CANDIDATES))
        outcomes = await self._load_details(selected)
        items: list[IndexerItem] = []
        failures: list[HttpError] = []
        successes = 0
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                failures.append(
                    outcome if isinstance(outcome, HttpError)
                    else HttpInvalidResponse("Aipan detail response could not be parsed")
                )
                continue
            successes += 1
            items.extend(outcome)

        if failures and successes == 0:
            raise next((error for error in failures if isinstance(error, IndexerChallengeRequired)), failures[0])
        # 站点状态展示最后一个详情错误，明确的人机挑战优先于普通请求失败。
        failures.sort(key=lambda error: isinstance(error, IndexerChallengeRequired))
        errors = tuple(
            IndexerProviderError(self.site_id, error.code, "Aipan 部分资源获取失败")
            for error in failures
        )
        total = payload.get("total")
        upstream_truncated = type(total) is int and total > len(movies)
        if len(selected) < len(candidates) or upstream_truncated:
            # 剩余的上游条目无法校验和去重，不能用目录原始总数作为分母。
            errors += (IndexerProviderError(
                self.site_id, "coverage_limited", "本轮仅检索部分爱盼作品候选",
                checked_candidates=len(selected), total_candidates=None if upstream_truncated else len(candidates),
            ),)
        return self._page(request, items, errors=errors)

    async def _load_details(self, candidates: list[tuple[str, str]]) -> list[list[IndexerItem] | BaseException]:
        tasks = [asyncio.create_task(self._load_detail(*candidate)) for candidate in candidates]
        try:
            return await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            pending = [task for task in tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _load_detail(self, movie_id: str, movie_title: str) -> list[IndexerItem]:
        try:
            detail_url = fixed_host_join(self.base_url, f"/api/movies/{quote(movie_id, safe='')}/magnet-links")
            response = await self._get(detail_url, headers={"Referer": self.base_url})
            self._validate_response(response)
            payload = self._parse_json(response.body, "Aipan detail")
            resources = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(resources, list):
                raise HttpInvalidResponse("Aipan resource response omitted items")

            page_url = fixed_host_join(self.base_url, f"/movie/{quote(movie_id, safe='')}")
            items: list[IndexerItem] = []
            for resource in resources:
                if not isinstance(resource, dict):
                    continue
                raw_url = html.unescape(str(resource.get("url") or "").strip())
                if str(resource.get("kind") or "").lower() != "magnet" and not raw_url.lower().startswith("magnet:"):
                    continue
                if not magnet_infohash(raw_url):
                    continue
                release_title = str(resource.get("name") or "").strip()
                work_title = movie_title.strip()
                if release_title and work_title:
                    release_folded = unicodedata.normalize("NFKC", release_title).casefold()
                    work_folded = unicodedata.normalize("NFKC", work_title).casefold()
                    title = release_title if work_folded in release_folded else f"{release_title} — {work_title}"
                else:
                    title = release_title or work_title
                if not title:
                    continue
                size_text = str(resource.get("sizeLabel") or "").strip() or None
                items.append(IndexerItem(
                    site_id=self.site_id,
                    site_name=self.site_name,
                    title=title,
                    detail_url=page_url,
                    category=str(resource.get("category") or "Aipan"),
                    size_text=size_text,
                    size_bytes=parse_size_bytes(size_text),
                    download_state="ready",
                    download_kinds=("magnet",),
                    magnet=raw_url,
                ))
            return items
        except HttpError:
            raise
        except Exception as exc:
            raise HttpInvalidResponse("Aipan detail response could not be parsed") from exc

    async def _get(self, url: str, **kwargs):
        try:
            return await self.http.get(url, **kwargs)
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise IndexerTimeout("Aipan request timed out") from exc
        except HttpError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise IndexerUnavailable("Aipan request failed") from exc
        except Exception as exc:
            raise IndexerUnavailable("Aipan request failed") from exc

    @staticmethod
    def _parse_json(body: bytes, stage: str):
        try:
            return json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpInvalidResponse(f"Aipan {stage} response was malformed") from exc

    @staticmethod
    def _validate_response(response: HttpResponse) -> None:
        status = response.status_code
        if status == 429:
            raise IndexerRateLimited("Aipan returned HTTP 429")
        if (
            response.headers.get("cf-mitigated", "").strip().lower() == "challenge"
            or is_likely_challenge_page(response.body)
        ):
            raise IndexerChallengeRequired("Aipan returned a verification challenge")
        if status >= 500 or status in {403, 404}:
            raise IndexerUnavailable(f"Aipan returned HTTP {status}")
        if status != 200:
            raise HttpInvalidResponse(f"Aipan returned HTTP {status}")
        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/json" and not content_type.endswith("+json"):
            raise HttpInvalidResponse("Aipan returned a non-JSON response")

    @staticmethod
    def _page(
        request: IndexerSearchRequest,
        items: list[IndexerItem],
        *,
        errors: tuple[IndexerProviderError, ...] = (),
    ) -> IndexerPage:
        return IndexerPage(
            items=items,
            page=request.page,
            has_more=False,
            pagination_supported=False,
            errors=errors,
            complete=not errors,
        )
