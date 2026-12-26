"""Emby / Jellyfin 多实例媒体反代管理 API。"""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Request

from app.repositories import media_proxy as media_proxy_repo
from app.modules.media_proxy import (
    ProxyUpstreamBodyTooLarge,
    clear_signed_url_cache,
    get_media_proxy_manager,
    media_proxy_instance_status,
    media_proxy_runtime_snapshot,
    probe_media_proxy_instance,
    signed_url_cache_metrics,
    validate_listen_host,
    validate_upstream_url,
)
from app.modules.media_proxy_forwarding import (
    decode_trusted_proxy_cidrs,
    encode_trusted_proxy_cidrs,
    normalize_trusted_proxy_cidrs,
)
from app.modules.media_server_profiles import (
    list_configured_profiles,
    media_proxy_binding_identity,
    media_server_upstream_identity,
    resolve_proxy_instance,
)
from app.web import api_error, api_response, require_api_login
from app.database import row_value

router = APIRouter(prefix="/api/media-proxy")
_MASK = "********"
_PROBE_ERROR_PAYLOADS = {
    "redirect_not_allowed": {"error": "上游返回重定向，尚未验证媒体服务连接"},
    "invalid_response": {"error": "上游未返回有效的媒体服务器系统信息"},
}


def _manager(request: Request):
    return getattr(request.app.state, "media_proxy_manager", get_media_proxy_manager())


def _boolean_value(value, *, default: bool = False, label: str = "转发头信任开关") -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{label}无效")


def _instance_json(row, runtime: dict[int, dict[str, Any]] | None) -> dict:
    status = media_proxy_instance_status(row, runtime)
    config_source = str(row["config_source"] or "custom")
    source_label = "自定义上游"
    upstream_url = str(row["upstream_url"] or "")
    upstream_identity = ""
    has_api_key = bool(row["api_key"])
    try:
        resolved = resolve_proxy_instance(row, require_available=False)
        upstream_url = str(resolved.get("upstream_url") or upstream_url)
        has_api_key = bool(resolved.get("api_key"))
        source_label = str(resolved.get("source_label") or source_label)
        if upstream_url:
            upstream_identity = media_server_upstream_identity(resolved["server_type"], upstream_url)
    except ValueError:
        labels = {profile.source: profile.label for profile in list_configured_profiles()}
        source_label = labels.get(config_source, source_label)
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "server_type": row["server_type"],
        "config_source": config_source,
        "source_label": source_label,
        "upstream_url": upstream_url,
        "upstream_identity": upstream_identity,
        "api_key": _MASK if has_api_key else "",
        "has_api_key": has_api_key,
        "listen_host": row["listen_host"],
        "listen_port": int(row["listen_port"]),
        "local_root": row["local_root"] or "",
        "trust_forwarded_headers": bool(
            int(row_value(row, "trust_forwarded_headers", 0) or 0)
        ),
        "trusted_proxy_cidrs": list(
            decode_trusted_proxy_cidrs(
                row_value(row, "trusted_proxy_cidrs_json", "[]")
            )
        ),
        "enabled": bool(row["enabled"]),
        "status": "stopped" if status == "disabled" else status,
        "last_error": row["last_error"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "proxy_url": f"http://{_display_host(row['listen_host'])}:{int(row['listen_port'])}",
    }


def _binding_json(row, upstream_identity: str) -> dict:
    return {
        "id": int(row["id"]),
        "instance_id": int(row["instance_id"]),
        "media_item_id": row["media_item_id"],
        "media_source_id": row["media_source_id"] or "",
        "source_type": row["source_type"],
        "guangya_file_id": row["guangya_file_id"] or "",
        "local_relative_path": row["local_relative_path"] or "",
        "enabled": bool(row["enabled"]),
        "needs_review": not upstream_identity or row["upstream_identity"] != upstream_identity,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _display_host(host: str) -> str:
    if host in {"0.0.0.0", "::"}:
        return "127.0.0.1"
    return f"[{host}]" if ":" in host else host


def _validated_instance(data: dict, existing=None) -> tuple[dict | None, str]:
    name = str(data.get("name") or "").strip()
    existing_source = str(existing["config_source"] or "custom") if existing is not None else "custom"
    config_source = str(data.get("config_source") or existing_source).strip().lower()
    if not name or len(name) > 100:
        return None, "实例名称必填且不能超过 100 字符"
    if config_source not in {"configured:jellyfin", "configured:emby", "custom"}:
        return None, "媒体服务器来源无效"
    try:
        listen_host = validate_listen_host(str(data.get("listen_host") or "127.0.0.1"))
        raw_port: Any = data.get("listen_port")
        listen_port = int(raw_port)
    except (TypeError, ValueError) as exc:
        return None, str(exc)
    if listen_port < 1024 or listen_port > 65535:
        return None, "监听端口必须在 1024 到 65535 之间"
    local_root = str(data.get("local_root") or "").strip()
    if local_root:
        root = Path(local_root).expanduser()
        if not root.is_absolute():
            return None, "本地媒体根目录必须是绝对路径"
        local_root = str(root.resolve(strict=False))

    existing_trust = bool(
        int(row_value(existing, "trust_forwarded_headers", 0) or 0)
    )
    try:
        trust_forwarded_headers = _boolean_value(
            data.get("trust_forwarded_headers"),
            default=existing_trust,
        )
        trusted_proxy_cidrs = normalize_trusted_proxy_cidrs(
            data.get(
                "trusted_proxy_cidrs",
                row_value(existing, "trusted_proxy_cidrs_json", "[]"),
            )
        )
    except ValueError as exc:
        return None, str(exc)
    if trust_forwarded_headers and not trusted_proxy_cidrs:
        return None, "启用转发头信任时至少填写一个可信代理地址"

    try:
        enabled = _boolean_value(data.get("enabled", True), label="实例启用开关")
    except ValueError as exc:
        return None, str(exc)
    if config_source == "custom":
        server_type = str(data.get("server_type") or "jellyfin").strip().lower()
        if server_type not in {"jellyfin", "emby"}:
            return None, "服务器类型只支持 Jellyfin 或 Emby"
        try:
            upstream_url = validate_upstream_url(str(data.get("upstream_url") or ""))
        except ValueError as exc:
            return None, str(exc)
        api_key = str(data.get("api_key") or "").strip()
        if api_key == _MASK and existing is not None:
            api_key = str(existing["api_key"] or "")
    else:
        server_type = config_source.split(":", 1)[1]
        if enabled:
            try:
                resolve_proxy_instance({
                    "config_source": config_source,
                    "server_type": server_type,
                    "upstream_url": "",
                    "api_key": "",
                })
            except ValueError as exc:
                return None, str(exc)
        upstream_url = ""
        api_key = ""
    return {
        "name": name,
        "server_type": server_type,
        "config_source": config_source,
        "upstream_url": upstream_url,
        "api_key": api_key,
        "listen_host": listen_host,
        "listen_port": listen_port,
        "local_root": local_root,
        "trust_forwarded_headers": 1 if trust_forwarded_headers else 0,
        "trusted_proxy_cidrs_json": encode_trusted_proxy_cidrs(
            trusted_proxy_cidrs
        ),
        "enabled": 1 if enabled else 0,
    }, ""


def _validated_binding(data: dict, instance) -> tuple[dict | None, str]:
    media_item_id = str(data.get("media_item_id") or "").strip()
    media_source_id = str(data.get("media_source_id") or "").strip()
    source_type = str(data.get("source_type") or "").strip().lower()
    guangya_file_id = str(data.get("guangya_file_id") or "").strip()
    if not media_item_id or len(media_item_id) > 200:
        return None, "媒体项目 ID 必填且不能超过 200 字符"
    if source_type == "local":
        return None, "本地媒体由 Jellyfin/Emby 处理，不再支持本地绑定"
    if source_type != "guangya":
        return None, "播放来源只支持 guangya"
    if not guangya_file_id:
        return None, "光鸭绑定必须填写文件 ID"
    try:
        enabled = _boolean_value(data.get("enabled", True), label="映射启用开关")
    except ValueError as exc:
        return None, str(exc)
    return {
        "media_item_id": media_item_id,
        "media_source_id": media_source_id,
        "source_type": source_type,
        "guangya_file_id": guangya_file_id,
        "local_relative_path": "",
        "enabled": int(enabled),
    }, ""


async def _reconcile(request: Request, instance_id: int):
    if not bool(getattr(request.app.state, "background_services_enabled", False)):
        return {"started": [], "stopped": [], "failed": {}}
    return await _manager(request).reconcile(instance_id=instance_id)


@router.get("")
async def list_instances(request: Request):
    require_api_login(request)
    runtime, _ = media_proxy_runtime_snapshot(_manager(request))
    return api_response([
        _instance_json(row, runtime)
        for row in await asyncio.to_thread(media_proxy_repo.list_media_proxy_instances)
    ])


@router.get("/profiles")
async def list_profiles(request: Request):
    require_api_login(request)
    return api_response([profile.public_dict() for profile in list_configured_profiles()])


@router.get("/sessions")
async def list_playback_sessions(
    request: Request,
    instance_id: int | None = None,
    status: str = "",
    source: str = "",
    page: int = 1,
    page_size: int = 20,
):
    require_api_login(request)
    try:
        sessions = await asyncio.to_thread(
            media_proxy_repo.list_media_proxy_playback_sessions,
            instance_id=instance_id,
            status=status,
            source=source,
            page=page,
            page_size=page_size,
        )
        return api_response(sessions)
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.get("/records")
async def list_playback_records(
    request: Request,
    instance_id: int | None = None,
    session_id: int | None = None,
    unlinked: bool = False,
    status: str = "",
    source: str = "",
    page: int = 1,
    page_size: int = 50,
):
    require_api_login(request)
    try:
        records = await asyncio.to_thread(
            media_proxy_repo.list_media_proxy_playback_records,
            instance_id=instance_id,
            session_id=session_id,
            unlinked=unlinked,
            status=status,
            source=source,
            page=page,
            page_size=page_size,
        )
        return api_response(records)
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.delete("/records")
async def clear_playback_records(request: Request, data: dict = Body(...)):
    require_api_login(request)
    if set(data) - {"confirm", "instance_id"}:
        return api_error("请求包含不允许的字段", 400)
    if data.get("confirm") != "CLEAR PLAYBACK RECORDS":
        return api_error("确认文本无效", 400)
    instance_id = data.get("instance_id")
    if instance_id is not None:
        if isinstance(instance_id, bool):
            return api_error("instance_id 无效", 400)
        try:
            instance_id = int(instance_id)
        except (TypeError, ValueError):
            return api_error("instance_id 无效", 400)
    deleted = await asyncio.to_thread(
        media_proxy_repo.clear_media_proxy_playback_records, instance_id=instance_id
    )
    return api_response({"deleted": deleted})


@router.get("/cache-metrics")
async def cache_metrics(request: Request, instance_id: int | None = None):
    require_api_login(request)
    return api_response(signed_url_cache_metrics(instance_id))


@router.post("")
async def create_instance(request: Request, data: dict = Body(...)):
    require_api_login(request)
    payload, error = _validated_instance(data)
    if payload is None:
        return api_error(error or "实例参数校验失败", 400)
    try:
        instance_id = await asyncio.to_thread(
            media_proxy_repo.add_media_proxy_instance, **payload
        )
    except sqlite3.IntegrityError:
        return api_error("监听地址和端口已被其他实例占用", 409)
    result = await _reconcile(request, instance_id)
    row = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    runtime, _ = media_proxy_runtime_snapshot(_manager(request))
    return api_response({"success": True, "instance": _instance_json(row, runtime), "runtime": result}, 201)


@router.put("/{instance_id}")
async def update_instance(instance_id: int, request: Request, data: dict = Body(...)):
    require_api_login(request)
    existing = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    if not existing:
        return api_error("媒体反代实例不存在", 404)
    payload, error = _validated_instance(data, existing)
    if payload is None:
        return api_error(error or "实例参数校验失败", 400)
    try:
        await asyncio.to_thread(media_proxy_repo.update_media_proxy_instance, instance_id, payload)
    except sqlite3.IntegrityError:
        return api_error("监听地址和端口已被其他实例占用", 409)
    clear_signed_url_cache(instance_id)
    result = await _reconcile(request, instance_id)
    row = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    runtime, _ = media_proxy_runtime_snapshot(_manager(request))
    return api_response({"success": True, "instance": _instance_json(row, runtime), "runtime": result})


@router.delete("/{instance_id}")
async def delete_instance(instance_id: int, request: Request):
    require_api_login(request)
    existing = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    if not existing:
        return api_error("媒体反代实例不存在", 404)
    await asyncio.to_thread(
        media_proxy_repo.update_media_proxy_instance, instance_id, {"enabled": 0}
    )
    clear_signed_url_cache(instance_id)
    await _reconcile(request, instance_id)
    if not await asyncio.to_thread(media_proxy_repo.delete_media_proxy_instance, instance_id):
        return api_error("媒体反代实例不存在", 404)
    return api_response({"success": True})


@router.post("/{instance_id}/reload")
async def reload_instance(instance_id: int, request: Request):
    require_api_login(request)
    if not await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id):
        return api_error("媒体反代实例不存在", 404)
    clear_signed_url_cache(instance_id)
    result = await _reconcile(request, instance_id)
    return api_response({"success": True, "runtime": result})


@router.post("/{instance_id}/test")
async def test_instance(instance_id: int, request: Request):
    require_api_login(request)
    try:
        row = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
        result = await probe_media_proxy_instance(resolve_proxy_instance(row), timeout_seconds=10.0)
    except LookupError:
        return api_error("媒体反代实例不存在", 404)
    except ProxyUpstreamBodyTooLarge:
        return api_error("上游响应过大", 502)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        return api_error(f"连接失败：{exc}", 502)
    connection_status = result["connection_status"]
    success = connection_status == "reachable"
    return api_response({
        "success": success,
        "status_code": result["status_code"],
        "elapsed_ms": result["latency_ms"],
        **_PROBE_ERROR_PAYLOADS.get(connection_status, {}),
    }, 200 if success else 502)


@router.get("/{instance_id}/bindings")
async def list_bindings(instance_id: int, request: Request):
    require_api_login(request)
    instance = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    if not instance:
        return api_error("媒体反代实例不存在", 404)
    try:
        upstream_identity = media_proxy_binding_identity(instance)
    except ValueError:
        upstream_identity = ""
    return api_response([
        _binding_json(row, upstream_identity)
        for row in await asyncio.to_thread(media_proxy_repo.list_media_proxy_bindings, instance_id)
    ])


@router.post("/{instance_id}/bindings")
async def create_binding(instance_id: int, request: Request, data: dict = Body(...)):
    require_api_login(request)
    instance = await asyncio.to_thread(media_proxy_repo.get_media_proxy_instance, instance_id)
    if not instance:
        return api_error("媒体反代实例不存在", 404)
    payload, error = _validated_binding(data, instance)
    if payload is None:
        return api_error(error or "绑定参数校验失败", 400)
    expected_identity = data.get("upstream_identity")
    if not isinstance(expected_identity, str) or len(expected_identity) != 64:
        return api_error("缺少有效的上游实例身份，请刷新实例列表后重新打开映射窗口", 400)
    try:
        row = await asyncio.to_thread(
            media_proxy_repo.create_media_proxy_binding,
            instance_id=instance_id, expected_upstream_identity=expected_identity, **payload,
        )
    except media_proxy_repo.MediaProxyBindingUpstreamChanged as exc:
        return api_error(str(exc), 409)
    except sqlite3.IntegrityError:
        return api_error("该媒体项目和媒体源已经存在绑定", 409)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    return api_response({"success": True, "binding": _binding_json(row, row["upstream_identity"])}, 201)


@router.delete("/{instance_id}/bindings/{binding_id}")
async def delete_binding(instance_id: int, binding_id: int, request: Request):
    require_api_login(request)
    if not await asyncio.to_thread(
        media_proxy_repo.delete_media_proxy_binding, binding_id, instance_id
    ):
        return api_error("媒体绑定不存在", 404)
    return api_response({"success": True})
