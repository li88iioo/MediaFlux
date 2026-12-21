"""平台海报单次有界读取：签名之外仍执行固定主机、DNS/IP 与图片内容检查。"""
from __future__ import annotations

import asyncio
import re

import httpx
from bs4 import BeautifulSoup

from app.clients.http import FixedHostHttpClient
from app.indexers.config import MIKAN_URL
from app.modules.image_payload import (
    SAFE_IMAGE_MIME_TYPES,
    ImagePayloadError,
    matches_image_magic,
)

from .http import CalendarHttp, _bounded_resolver
from .posters import (
    PLATFORM_IMAGE_HOSTS,
    canonical_platform_poster_key,
    platform_poster_key,
)

MAX_PLATFORM_IMAGE_BYTES = 2 * 1024 * 1024


async def mikan_poster_key(episode_id: str) -> str:
    """只认本分集页面的作品海报，排除正文截图和其它推荐。"""
    if not re.fullmatch("[0-9a-f]{40}", episode_id):
        return ""
    client = CalendarHttp(PLATFORM_IMAGE_HOSTS["mikan"], max_requests=1)
    try:
        page = await client.get_text(f"{MIKAN_URL}Home/Episode/{episode_id}")
    finally:
        await client.aclose()
    soup = BeautifulSoup(page, "lxml")
    if not soup.select_one(f'a.episode-btn[href$="/{episode_id}.torrent"]'):
        return ""
    posters = soup.select(".bangumi-poster[style]")
    if len(posters) != 1:
        return ""
    style = str(posters[0]["style"])
    match = re.search(r"""background-image:\s*url\(\s*['"]?(/images/Bangumi/[^'")\s]+)""", style)
    return platform_poster_key("mikan", MIKAN_URL.rstrip("/") + match[1]) if match else ""


async def fetch_platform_poster(source: str, key: str, *, transport=None, resolver=None) -> tuple[bytes, str]:
    key = canonical_platform_poster_key(source, key)
    if not key:
        raise ImagePayloadError("invalid platform poster key")
    client = FixedHostHttpClient(
        allowed_hosts=frozenset({key.split("/", 1)[0]}), timeout_seconds=10,
        max_response_bytes=MAX_PLATFORM_IMAGE_BYTES, max_redirects=0,
        pin_resolved_address=True, resolver=_bounded_resolver(resolver), require_identity_encoding=True,
        transport=transport or httpx.AsyncHTTPTransport(retries=0),
        user_agent="Mozilla/5.0 (compatible; MediaFluxCalendar/1.0)",
    )
    try:
        async with asyncio.timeout(12):
            # 全新无凭据客户端；不使用带整请求重试的 get，不跟随任何跳转。
            response = await client._request("GET", "https://" + key, max_redirects=0, headers={
                "Accept": "image/jpeg,image/png,image/webp,image/avif,image/gif",
                "Accept-Encoding": "identity",
            })
        if response.status_code != 200:
            raise ImagePayloadError("upstream platform image failed")
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if (content_type not in SAFE_IMAGE_MIME_TYPES
                or not matches_image_magic(content_type, response.body)):
            raise ImagePayloadError("invalid upstream platform image")
        return response.body, content_type
    finally:
        await client.aclose()
