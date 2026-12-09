"""只读的软件更新检查；不静默下载，也不在应用内替换二进制。"""
from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from http.client import HTTPException
from time import monotonic
from typing import Any, Callable
from urllib.request import Request, urlopen

from app.semver import VersionOrder, version_order
from app.version import BuildInfo

_RELEASES_API = "https://api.github.com/repos/li88iioo/MediaFlux/releases?per_page=20"
_MAX_RESPONSE_BYTES = 1024 * 1024


class UpdateCheckError(RuntimeError):
    """远端发布信息无法被安全解析。"""


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    update_available: bool
    prerelease: bool
    release_url: str
    published_at: str
    recommended_asset_name: str
    recommended_asset_url: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _select_asset(release: dict[str, Any]) -> tuple[str, str]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        return "", ""
    for suffix in (".tar.gz", ".zip"):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            if name.endswith(suffix) and url.startswith("https://github.com/"):
                return name, url
    return "", ""


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise UpdateCheckError("检查更新超时")
    return remaining


def _read_response(response: Any, deadline: float) -> bytes:
    declared = str(getattr(response, "headers", {}).get("Content-Length", ""))
    if declared.isdigit() and int(declared) > _MAX_RESPONSE_BYTES:
        raise UpdateCheckError("更新响应体过大")
    payload = bytearray()
    read_chunk = getattr(response, "read1", response.read)
    while True:
        remaining = _remaining(deadline)
        # urllib 的 HTTPResponse.read1 只读一次底层缓冲；每段等待共享同一个截止时间。
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        available = _MAX_RESPONSE_BYTES + 1 - len(payload)
        chunk = read_chunk(min(65536, available))
        _remaining(deadline)
        payload.extend(chunk)
        if len(payload) > _MAX_RESPONSE_BYTES:
            raise UpdateCheckError("更新响应体过大")
        if not chunk:
            return bytes(payload)


def _release_pages(version: str, opener: Callable[..., Any], timeout: float) -> Iterator[list[Any]]:
    deadline = monotonic() + timeout
    for page in range(1, 11):
        remaining = _remaining(deadline)
        # 只向同一仓库取下一页，不使用远端提供的任意 URL。
        url = _RELEASES_API if page == 1 else f"{_RELEASES_API}&page={page}"
        request = Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MediaFlux/{version}",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        try:
            with opener(request, timeout=remaining) as response:
                payload = json.loads(_read_response(response, deadline).decode("utf-8"))
                links = response.headers.get("Link", "")
        except (HTTPException, OSError, ValueError) as exc:
            raise UpdateCheckError(f"无法检查更新：{type(exc).__name__}") from exc
        if not isinstance(payload, list):
            raise UpdateCheckError("更新服务返回了无效数据")
        yield payload
        if 'rel="next"' not in links:
            return
    raise UpdateCheckError("发布记录超过检查范围，无法确定最新版本")


def check_for_updates(
    *,
    build: BuildInfo | None = None,
    include_prerelease: bool = False,
    timeout: float = 5.0,
    opener: Callable[..., Any] = urlopen,
) -> UpdateInfo:
    """查询 GitHub Release，仅返回建议；下载与安装必须由用户主动完成。"""
    current = build or BuildInfo.current()
    best: tuple[VersionOrder, dict[str, Any]] | None = None
    for payload in _release_pages(current.version, opener, timeout):
        for release in payload:
            if not isinstance(release, dict) or release.get("draft") is True:
                continue
            try:
                order = version_order(str(release.get("tag_name") or ""))
            except ValueError:
                continue
            if not include_prerelease and (not order.stable or release.get("prerelease") is True):
                continue
            if best is None or order > best[0]:
                best = order, release
    if best is None:
        raise UpdateCheckError("没有找到可用的发布版本")
    order, latest = best
    latest_version = str(latest["tag_name"]).strip().removeprefix("v")
    try:
        current_order = version_order(current.version)
    except ValueError as exc:
        raise UpdateCheckError(f"无法识别版本号：{current.version}") from exc
    asset_name, asset_url = _select_asset(latest)
    release_url = str(latest.get("html_url") or "")
    if release_url and not release_url.startswith("https://github.com/"):
        release_url = ""
    return UpdateInfo(
        current_version=current.version.removeprefix("v"),
        latest_version=latest_version,
        update_available=order > current_order,
        prerelease=not order.stable or bool(latest.get("prerelease")),
        release_url=release_url,
        published_at=str(latest.get("published_at") or ""),
        recommended_asset_name=asset_name,
        recommended_asset_url=asset_url,
    )
