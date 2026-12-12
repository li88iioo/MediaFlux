"""光鸭原画 302 与同一签名 STRM 的云端画质发现/解析。"""
from __future__ import annotations

import hashlib
import logging
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.clients.guangya import (
    GuangYaClient,
    close_guangya_client,
    is_guangya_read_retryable,
    is_guangya_unauthorized,
    propagate_guangya_download_url_failures,
)
from app.logger import get_logger, log_throttled
from app.modules.media_proxy import (
    PLAYGY_SIGNED_URL_TIMEOUT_SECONDS,
    SignedUrlCacheResult,
    _SignedMediaProbeCapacityError,
    _parse_range,
    media_content_type,
    playgy_signed_urls as _playgy_signed_urls,
    resolve_guangya_playback,
    run_signed_media_probe_sync,
)

logger = get_logger(__name__)
router = APIRouter()
_PLAYGY_HEAD_VERSION_TIMEOUT = 2.0


def _playgy_response_etag(value: str) -> str:
    digest = hashlib.sha256((value or "").encode("utf-8")).hexdigest()
    return f'"mf-{digest}"'


def _playgy_current_version(file_id: str, deadline: float) -> tuple[str, int] | None:
    client = None
    try:
        client = GuangYaClient()
        remaining = deadline - time.monotonic()
        if not client.logged_in or remaining <= 0:
            return None
        return client.playback_file_version(file_id, timeout=remaining)
    except Exception as exc:
        logger.debug("[HEAD] 光鸭版本核对不可用 type=%s", type(exc).__name__)
        return None
    finally:
        close_guangya_client(client)


def play_gy(
    file_id: str, etag: str, size: str, filename: str,
    request: Request = None,  # type: ignore[assignment]
    v: str = "", sig: str = "", enc: str = "",
    view: str = "", quality: str = "",
):
    from app.modules.playgy_signing import decode_playgy_path_value, verify_playgy

    try:
        file_id = decode_playgy_path_value(file_id, enc)
        etag = decode_playgy_path_value(etag, enc)
    except ValueError:
        return JSONResponse({"error": "播放地址编码无效"}, status_code=400)

    if not sig:
        return JSONResponse({"error": "播放地址缺少有效签名"}, status_code=403)
    if not verify_playgy(file_id, etag, size, v, sig):
        return JSONResponse({"error": "播放地址签名无效"}, status_code=403)
    is_head = str(getattr(request, "method", "")).upper() == "HEAD"
    if view not in {"", "variants", "resolve"} or bool(quality) != (view == "resolve"):
        return JSONResponse({"error": "画质查询参数无效"}, status_code=400)
    if view and is_head:
        return JSONResponse({"error": "画质查询请使用 GET"}, status_code=405, headers={"Allow": "GET"})
    content_length = 0
    if is_head:
        try:
            content_length = int(size)
        except (TypeError, ValueError):
            return JSONResponse({"error": "播放文件大小无效"}, status_code=400)
        if content_length < 0:
            return JSONResponse({"error": "播放文件大小无效"}, status_code=400)
    try:
        deadline = time.monotonic() + PLAYGY_SIGNED_URL_TIMEOUT_SECONDS
        signed_version = (etag, size)
        snapshot = _playgy_signed_urls.file_version_snapshot(file_id) if content_length else None

        def resolve(
            file_version: tuple[str, str] = signed_version, *, refresh: bool = False,
        ) -> SignedUrlCacheResult | dict | None:
            with propagate_guangya_download_url_failures():
                return resolve_guangya_playback(
                    file_id, deadline=deadline, cache=None if view else _playgy_signed_urls,
                    file_version=file_version, refresh=refresh, quality=quality if view == "resolve" else None,
                    user_agent=request.headers.get("user-agent", "") if request is not None else "",
                )

        result = run_signed_media_probe_sync(resolve, deadline=deadline)
        if result is None:
            logger.warning("playgy 被访问但光鸭未登录")
            _playgy_signed_urls.clear()
            return JSONResponse({"error": "光鸭未登录"}, status_code=503)
        if view:
            return JSONResponse(
                {"protocol": "mediaflux.playback.v1", **result},
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        assert isinstance(result, SignedUrlCacheResult)
        if result.url:
            verified_version = None
            if snapshot is not None:
                version_deadline = min(deadline, time.monotonic() + _PLAYGY_HEAD_VERSION_TIMEOUT)
                try:
                    current_version = run_signed_media_probe_sync(
                        _playgy_current_version, file_id, version_deadline, deadline=version_deadline,
                    )
                except (TimeoutError, _SignedMediaProbeCapacityError):
                    current_version = None
                if current_version is not None:
                    observed = (current_version[0], str(current_version[1]))
                    latest = _playgy_signed_urls.observe_file_version(file_id, observed, signed_version, expected=snapshot)
                    if latest == observed:
                        verified_version = observed
                    if latest is None or result.file_version != latest:
                        result = run_signed_media_probe_sync(
                            resolve, latest or signed_version, refresh=latest is None, deadline=deadline,
                        )
                        if result is None:
                            return JSONResponse({"error": "光鸭未登录"}, status_code=503)
                        assert isinstance(result, SignedUrlCacheResult)
                        if not result.url:
                            return JSONResponse({"error": "无法获取直链"}, status_code=404)
            # 正长度只在当前对象的版本和大小都吻合时用于本地范围计算。
            if verified_version == (etag, str(content_length)) == result.file_version:
                logger.debug(
                    "[HEAD] 光鸭 file_id=%s cache_hit=%s",
                    file_id,
                    result.cache_hit,
                )
                response_etag = _playgy_response_etag(etag)
                response_headers = {
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-store",
                    "ETag": response_etag,
                    "Content-Type": media_content_type(filename),
                    "Pragma": "no-cache",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                }
                range_value = (request.headers.get("range", "")
                    if request is not None
                    else "").strip()
                if_range = (request.headers.get("if-range", "")
                    if request is not None
                    else "").strip()
                # If-Range 只接受本响应给出的强 entity-tag；weak tag、日期或
                # 其他 validator 均视为失配，并按完整表示返回 200。
                if range_value and if_range and if_range != response_etag:
                    range_value = ""
                try:
                    selected_range = _parse_range(range_value, content_length)
                except (TypeError, ValueError):
                    response_headers["Content-Range"] = (
                        f"bytes */{content_length}"
                    )
                    return Response(
                        status_code=416,
                        headers=response_headers,
                    )
                if selected_range is None:
                    response_headers["Content-Length"] = str(content_length)
                    return Response(
                        status_code=200,
                        headers=response_headers,
                    )
                start, end = selected_range
                response_headers.update({
                    "Content-Length": str(end - start + 1),
                    "Content-Range": (
                        f"bytes {start}-{end}/{content_length}"
                    ),
                })
                return Response(
                    status_code=206,
                    headers=response_headers,
                )
            status_code = 307 if is_head else 302
            logger.debug("[%s] 光鸭 file_id=%s cache_hit=%s", status_code, file_id, result.cache_hit)
            return RedirectResponse(
                result.url,
                status_code=status_code,
                headers={
                    "Cache-Control": "no-store",
                    "Pragma": "no-cache",
                    "Referrer-Policy": "no-referrer",
                },
            )
        log_throttled(
            logger, logging.WARNING, "playgy-url-missing",
            "光鸭直链获取失败",
        )
        return JSONResponse({"error": "无法获取直链"}, status_code=404)
    except _SignedMediaProbeCapacityError:
        return JSONResponse({"error": "媒体直链探测繁忙，请稍后重试"}, status_code=503)
    except TimeoutError:
        log_throttled(
            logger, logging.WARNING, "playgy-timeout",
            "playgy 获取直链超时",
        )
        return JSONResponse({"error": "光鸭播放地址获取超时"}, status_code=504)
    except Exception as exc:
        if view and isinstance(exc, FileNotFoundError):
            return JSONResponse({"error": "所选画质已不可用，请刷新画质列表"}, status_code=404)
        stage = view or "original"
        upstream_status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        log_throttled(
            logger, logging.ERROR, f"playgy-error:{stage}:{type(exc).__name__}:{upstream_status}",
            "playgy 异常 stage=%s upstream_http=%s type=%s", stage, upstream_status, type(exc).__name__,
        )
        if not view and is_guangya_read_retryable(exc):
            return JSONResponse(
                {"error": "光鸭直链服务暂不可用，请稍后重试"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse({"error": "光鸭播放地址获取失败"}, status_code=502 if view or is_guangya_unauthorized(exc) else 500)

_PLAYGY_PATH = "/playgy/{file_id}/{etag}/{size}/{filename:path}"


@router.head(
    _PLAYGY_PATH,
    name="proxy.play_gy_head",
    operation_id="proxy_play_gy_head",
)
@router.get(
    _PLAYGY_PATH,
    name="proxy.play_gy_get",
    operation_id="proxy_play_gy_get",
)
def play_gy_endpoint(
    file_id: str,
    etag: str,
    size: str,
    filename: str,
    request: Request,
    v: str = "",
    sig: str = "",
    enc: str = "",
    view: str = "",
    quality: str = "",
):
    return play_gy(
        file_id,
        etag,
        size,
        filename,
        request=request,
        v=v,
        sig=sig,
        enc=enc,
        view=view,
        quality=quality,
    )
