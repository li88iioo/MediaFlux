"""下载管理 API：qBittorrent 实时状态与统一下载日志。"""
from __future__ import annotations

import hashlib
import logging
import re
import time

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile

from app import config
from app.indexers.downloads import DirectDownloadTargetChanged, capture_download_route
from app.agent.owner_routes import web_kernel_owner
from app.modules import magnet_batch
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.clients.qbittorrent import (
    QBConnectionTestError,
    QBittorrentClient,
    close_qbittorrent_client,
    validate_qb_url,
)
from app.logger import get_logger, log_throttled, redact_sensitive_text
from app.modules.download_dispatcher import (
    download_resubmit_capabilities,
    public_dispatch_summary,
    resubmit_download_request,
)
from app.modules.qb_control import (
    QB_DOWNLOAD_KEYS,
    QBControlConflict,
    QBControlSafetyUnavailable,
    QBControlStale,
    QBTaskRemovalUnconfirmed,
    assert_qb_control_allowed,
    qb_control_write_lease,
    qb_profile_revision,
    qb_task_control_revision,
    remove_qb_tasks,
    verify_qb_control_tasks,
)
from app.repositories.download_requests import (
    can_retry_download_local_import,
    delete_filtered_download_logs,
    download_display_title,
    download_log_page,
    download_request_attention_stages,
    retry_download_local_import,
)
from app.web import api_error, api_response, csrf_token, require_api_login
from app.repositories.download_requests import DOWNLOAD_TARGETS

logger = get_logger(__name__)
router = APIRouter(prefix="/api/downloads")

_QB_HASH_RE = re.compile(r"^[A-Fa-f0-9]{40,64}$")
_QB_BATCH_LIMIT = 200
_DOWNLOAD_BATCH_LIMIT = 100
_QB_ACTIONS = {"pause", "resume", "delete"}


def _normalize_qb_hashes(value) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("任务 hashes 必须是数组")
    raw_hashes = value
    if len(raw_hashes) > _QB_BATCH_LIMIT:
        raise ValueError(f"单次最多操作 {_QB_BATCH_LIMIT} 个任务")
    hashes: list[str] = []
    seen: set[str] = set()
    for raw in raw_hashes:
        if not isinstance(raw, str):
            raise ValueError("任务 hash 必须是字符串")
        value = raw.strip().lower()
        if not value:
            continue
        if not _QB_HASH_RE.fullmatch(value):
            raise ValueError("任务 hash 格式无效")
        if value not in seen:
            hashes.append(value)
            seen.add(value)
    if not hashes:
        raise ValueError("至少选择一个任务")
    return hashes


def _normalize_record_ids(value, *, field: str) -> list[int]:
    if not isinstance(value, list):
        raise ValueError(f"{field} 必须是数组")
    if len(value) > _DOWNLOAD_BATCH_LIMIT:
        raise ValueError(f"单次最多操作 {_DOWNLOAD_BATCH_LIMIT} 条记录")
    record_ids: list[int] = []
    seen: set[int] = set()
    for raw in value:
        if isinstance(raw, bool):
            raise ValueError("记录 ID 格式无效")
        if isinstance(raw, int):
            record_id = raw
        elif isinstance(raw, str) and raw.strip().isdigit():
            record_id = int(raw.strip())
        else:
            raise ValueError("记录 ID 格式无效")
        if record_id <= 0:
            raise ValueError("记录 ID 格式无效")
        if record_id not in seen:
            record_ids.append(record_id)
            seen.add(record_id)
    if not record_ids:
        raise ValueError("至少选择一条记录")
    return record_ids


def _normalize_attention_revisions(value) -> list[str]:
    if (not isinstance(value, list) or len(value) > 3
            or any(not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{64}", item) for item in value)):
        raise ValueError("待处理告警快照无效")
    return value


def _qb(settings: dict[str, str]) -> QBittorrentClient | None:
    url = settings["QB_URL"].strip()
    if not url:
        return None
    return QBittorrentClient(
        url=url,
        username=settings["QB_USERNAME"],
        password=settings["QB_PASSWORD"],
        api_key=settings["QB_API_KEY"],
    )


def _task_json(task, profile_revision: str) -> dict:
    return {
        "hash": task.hash,
        "control_revision": qb_task_control_revision(task, profile_revision=profile_revision),
        "name": task.name,
        "progress": task.progress,
        "state": task.state,
        "save_path": task.save_path,
        "size": task.size,
        "downloaded": task.downloaded,
        "dlspeed": task.dlspeed,
        "upspeed": task.upspeed,
        "eta": task.eta,
        "ratio": task.ratio,
        "category": task.category,
        "added_on": task.added_on,
    }


def _transfer_json(info) -> dict:
    return {
        "connection_status": info.connection_status,
        "dl_info_speed": info.dl_info_speed,
        "dl_info_data": info.dl_info_data,
        "up_info_speed": info.up_info_speed,
        "up_info_data": info.up_info_data,
        "dl_rate_limit": info.dl_rate_limit,
        "up_rate_limit": info.up_rate_limit,
        "dht_nodes": info.dht_nodes,
    }


def _attention_json(row) -> dict:
    return {
        "id": int(row["id"]),
        "title": download_display_title(row),
        "origin": str(row["origin"] or ""),
        "kind": str(row["kind"] or ""),
        "targets": str(row["targets"] or ""),
        "status": str(row["status"] or ""),
        "stages": download_request_attention_stages(row),
        "attention_revisions": download_requests_repo.download_attention_revisions(row),
        "retry_targets": download_resubmit_capabilities(row),
        "retry_local_import": can_retry_download_local_import(row),
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or row["created_at"] or ""),
    }


def _public_resubmit_result(result: dict, *, source_request_id: int, target: str) -> dict:
    public = public_dispatch_summary(result)
    if not public.get("review_required"):
        public.update(
            ok=bool(result.get("ok")),
            status=str(result.get("status") or "failed"),
            error=redact_sensitive_text(str(result.get("error") or ""))[:500],
        )
    return {
        **public,
        "source_request_id": source_request_id,
        "request_id": int(result.get("request_id") or 0),
        "target": target,
    }


_QB_TEST_ERRORS = {
    "authentication": "qBittorrent 已响应，但认证失败",
    "not_qb_api": "地址可达，但不是有效的 qBittorrent WebUI",
    "rate_limited": "qBittorrent 暂时限制了请求，请稍后重试",
    "server_error": "qBittorrent 服务端暂时不可用",
    "redirect": "qBittorrent 返回了重定向，请检查 WebUI 地址",
    "invalid_response": "qBittorrent 返回了无法识别的响应",
    "timeout": "连接 qBittorrent 超时，请检查地址和网络",
    "connection": "无法连接 qBittorrent，请检查地址、端口和网络",
}


@router.post("/qb/test")
def test_qb_connection(request: Request, data: object = Body(default=None)):
    """使用当前草稿测试 qB 网络与认证，不保存配置。"""
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("测试参数必须是 JSON 对象", 400)
    allowed = {"url", "username", "password", "api_key"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        return api_error(f"包含不允许的测试参数: {', '.join(unknown[:3])}", 400)

    try:
        url = validate_qb_url(str(data.get("url") or ""))
    except ValueError as exc:
        return api_error(str(exc), 400)
    saved_url = config.get("QB_URL", "").strip().rstrip("/")
    credentials = {}
    for field, key in (("password", "QB_PASSWORD"), ("api_key", "QB_API_KEY")):
        value = str(data.get(field) or "").strip()
        if value == "********":
            if url != saved_url:
                return api_error("修改 qB 地址后，请重新输入密码或 API Key", 400)
            value = config.get(key, "").strip()
        credentials[field] = value
    username = str(data.get("username") or "").strip()
    if not credentials["api_key"] and (not username or not credentials["password"]):
        return api_error("请填写 API Key，或同时填写用户名和密码", 400)

    client = QBittorrentClient(url=url, username=username, timeout=8, **credentials)
    started = time.perf_counter()
    try:
        versions = client.test_connection()
    except QBConnectionTestError as exc:
        return api_error(_QB_TEST_ERRORS.get(exc.code, _QB_TEST_ERRORS["connection"]), 502)
    finally:
        close_qbittorrent_client(client)
    latency_ms = max(1, round((time.perf_counter() - started) * 1000))
    return api_response({
        "success": True,
        "auth_mode": versions["auth_mode"],
        "app_version": versions["app"],
        "webapi_version": versions["webapi"],
        "latency_ms": latency_ms,
    })


@router.get("/overview")
def overview(request: Request):
    require_api_login(request)
    result: dict = {
        "qb": {
            "configured": False,
            "online": False,
            "tasks": [],
            "transfer": None,
            "error_code": "not_configured",
            "error": "未连接到 qBittorrent",
        },
    }
    client = None
    try:
        settings = config.get_many(QB_DOWNLOAD_KEYS)
        client = _qb(settings)
        if client is not None:
            profile_revision = qb_profile_revision(settings)
            result["qb"] = {
                "configured": True,
                "online": True,
                "tasks": [_task_json(t, profile_revision) for t in client.list_torrents()],
                "transfer": _transfer_json(client.get_transfer_info()),
                "version": client.get_version(),
                "error_code": "",
                "error": "",
            }
    except Exception as exc:
        log_throttled(
            logger, logging.WARNING, f"downloads-page-qb:{type(exc).__name__}",
            "下载页 qB 数据读取失败 type=%s", type(exc).__name__,
        )
        result["qb"].update({
            "configured": True,
            "error_code": "connection_failed",
            "error": "连接失败，请检查地址、认证信息和网络",
        })
    finally:
        close_qbittorrent_client(client)
    return api_response(result)


@router.get("/logs")
def logs(
    request: Request,
    source: str | None = Query(default=None),
    status: str | None = Query(default=None),
    keyword: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_api_login(request)
    return api_response(_logs(
        source=source or None,
        status=status or None,
        keyword=keyword.strip(),
        page=page,
        page_size=page_size,
    ))


@router.post("/logs/batch/clear")
def clear_logs_batch(request: Request, data: dict | None = Body(default=None)):
    """按 ID 或显式筛选快照清理日志，不停止任务或删除文件。"""
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("请求数据必须是 JSON 对象", 400)
    try:
        if data.get("scope") == "filtered":
            if set(data) != {"scope", "source", "status", "keyword", "through_id"}:
                raise ValueError("筛选清理必须且只能提供 scope/source/status/keyword/through_id")
            if any(not isinstance(data[key], str) for key in ("source", "status", "keyword")):
                raise ValueError("筛选条件必须是字符串")
            through_id = data["through_id"]
            if type(through_id) is not int or not 0 <= through_id <= 9223372036854775807:
                raise ValueError("日志快照 through_id 必须是非负整数")
            deleted = delete_filtered_download_logs(
                source=data["source"], status=data["status"], keyword=data["keyword"].strip(),
                through_id=through_id,
            )
            return api_response({"ok": True, "deleted": deleted, "requested": deleted, "missing": 0})
        if set(data) != {"log_ids"}:
            raise ValueError("日志清理参数无效")
        log_ids = _normalize_record_ids(data.get("log_ids"), field="log_ids")
    except ValueError as exc:
        return api_error(str(exc), 400)
    deleted_ids = download_requests_repo.delete_download_logs(log_ids)
    return api_response({
        "ok": True,
        "requested": len(log_ids),
        "deleted": len(deleted_ids),
        "missing": len(log_ids) - len(deleted_ids),
    })


@router.get("/issues")
def issues(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """返回与看板“下载待处理”相同口径的异常请求。"""
    require_api_login(request)
    total = download_requests_repo.count_download_requests_requiring_attention()
    pages = (total + page_size - 1) // page_size if total else 0
    effective_page = min(page, pages) if pages else 1
    rows = download_requests_repo.list_download_requests_requiring_attention(
        limit=page_size,
        offset=(effective_page - 1) * page_size,
    )
    route = capture_download_route("both")
    return api_response({
        "items": [_attention_json(row) for row in rows],
        "target_revisions": {target: route.revision(target) for target in DOWNLOAD_TARGETS},
        "page": effective_page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
    })


@router.post("/issues/batch/resubmit")
def resubmit_issues_batch(request: Request, data: dict | None = Body(default=None)):
    """逐条重新提交选中的待处理请求，并返回可审计的批量结果。"""
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("请求数据必须是 JSON 对象", 400)
    target = str(data.get("target") or "").strip().lower()
    if target not in DOWNLOAD_TARGETS:
        return api_error("下载目标无效", 400)
    try:
        request_ids = _normalize_record_ids(data.get("request_ids"), field="request_ids")
        revision = capture_download_route(target, expected_revision=data.get("expected_target_revision")).revision(target)
    except DirectDownloadTargetChanged as exc:
        return api_error(str(exc), 409)
    except ValueError as exc:
        return api_error(str(exc), 400)

    items: list[dict] = []
    counts = {"succeeded": 0, "partial": 0, "failed": 0, "skipped": 0, "manual_review": 0}
    for request_id in request_ids:
        row = download_requests_repo.get_download_request(request_id)
        if not row:
            counts["skipped"] += 1
            items.append({
                "source_request_id": request_id,
                "outcome": "skipped",
                "error": "待处理请求不存在",
            })
            continue
        if not download_request_attention_stages(row):
            counts["skipped"] += 1
            items.append({
                "source_request_id": request_id,
                "outcome": "skipped",
                "error": "该请求已经处理，无需重复提交",
            })
            continue
        capability = download_resubmit_capabilities(row).get(target) or {}
        if not capability.get("enabled"):
            counts["skipped"] += 1
            items.append({
                "source_request_id": request_id,
                "outcome": "skipped",
                "error": redact_sensitive_text(
                    str(capability.get("reason") or "当前目标不可重新提交")
                )[:500],
            })
            continue
        try:
            route = capture_download_route(target, expected_revision=revision)
            result = resubmit_download_request(
                request_id, target, qb_runtime_config=route.qb_runtime,
                guangya_credential_generation=route.generation, guangya_rules=route.cloud_rules,
            )
        except DirectDownloadTargetChanged as exc:
            counts["skipped"] += 1
            items.append({"source_request_id": request_id, "outcome": "skipped", "error": str(exc)})
            continue
        except Exception as exc:
            log_throttled(
                logger,
                logging.WARNING,
                f"download-batch-resubmit:{target}:{type(exc).__name__}",
                "批量重新提交下载请求存在失败 target=%s type=%s",
                target,
                type(exc).__name__,
            )
            result = {"review_required": True}

        public_result = _public_resubmit_result(
            result,
            source_request_id=request_id,
            target=target,
        )
        if public_result["duplicate"]:
            outcome = "skipped"
        elif public_result.get("review_required"):
            outcome = "manual_review"
        elif not public_result["ok"]:
            outcome = "failed"
        elif public_result["failed"]:
            outcome = "partial"
        else:
            outcome = "succeeded"
        counts[outcome] += 1
        items.append({**public_result, "outcome": outcome})

    completed = counts["succeeded"] + counts["partial"]
    review_required = counts.pop("manual_review")
    return api_response({
        "ok": completed > 0 and counts["failed"] == 0 and review_required == 0,
        "target": target,
        "requested": len(request_ids),
        "review_required": review_required,
        **counts,
        "items": items,
    })


@router.post("/issues/batch/clear")
def clear_issues_batch(request: Request, data: dict | None = Body(default=None)):
    """批量确认并隐藏待处理告警，保留请求、任务、文件与日志。"""
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("请求数据必须是 JSON 对象", 400)
    try:
        request_ids = _normalize_record_ids(data.get("request_ids"), field="request_ids")
        expected = None
        if "expected_revisions" in data:
            revisions = data["expected_revisions"]
            if not isinstance(revisions, dict) or revisions.keys() != {str(request_id) for request_id in request_ids}:
                raise ValueError("待处理告警快照须对应全部所选请求")
            expected = {request_id: _normalize_attention_revisions(revisions[str(request_id)])
                        for request_id in request_ids}
    except ValueError as exc:
        return api_error(str(exc), 400)
    result = download_requests_repo.clear_download_request_attentions(request_ids, expected_revisions=expected)
    skipped = len(result["not_attention"]) + len(result["not_found"])
    return api_response({
        "ok": True,
        "requested": len(request_ids),
        "cleared": len(result["cleared"]),
        "already_cleared": len(result["already_cleared"]),
        "skipped": skipped,
    })


@router.post("/issues/{request_id}/retry-local-import")
def retry_local_import_issue(request_id: int, request: Request):
    """修正来源配置后只恢复本地整理，不创建第二个下载请求。"""
    require_api_login(request)
    row = download_requests_repo.get_download_request(request_id)
    if row is None:
        return api_error("下载请求不存在", 404)
    if row["local_import_status"] == "cancelled":
        return api_error("该请求的自动入库已停止。如需整理，请在本地媒体中重新检查并预览。", 409)
    if not local_media_repo.list_local_media_sources(owner="admin", enabled_only=True):
        return api_error("请先配置并启用本地媒体来源，再重试整理", 400)
    if not retry_download_local_import(request_id):
        return api_error("该请求不能重试本地整理；已绑定任务请在本地媒体任务页重试", 409)
    from app.modules.download_tracker import get_download_tracker

    get_download_tracker().reload()
    return api_response({"ok": True, "request_id": request_id, "local_import_status": "pending"})


@router.post("/issues/{request_id}/resubmit")
def resubmit_issue(
    request_id: int,
    request: Request,
    data: dict | None = Body(default=None),
):
    """使用旧请求保留的资源重新提交到 qB、光鸭或两者。"""
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("请求数据必须是 JSON 对象", 400)
    target = str(data.get("target") or "").strip().lower()
    if target not in DOWNLOAD_TARGETS:
        return api_error("下载目标无效", 400)

    row = download_requests_repo.get_download_request(request_id)
    if not row:
        return api_error("待处理请求不存在", 404)
    if not download_request_attention_stages(row):
        return api_error("该请求已经处理，无需重复提交", 409)
    capability = download_resubmit_capabilities(row).get(target) or {}
    if not capability.get("enabled"):
        return api_error(str(capability.get("reason") or "当前目标不可重新提交"), 400)

    try:
        route = capture_download_route(target, expected_revision=data.get("expected_target_revision"))
        result = resubmit_download_request(
            request_id, target, qb_runtime_config=route.qb_runtime,
            guangya_credential_generation=route.generation, guangya_rules=route.cloud_rules,
        )
    except DirectDownloadTargetChanged as exc:
        return api_error(str(exc), 409)
    except Exception as exc:
        logger.exception(
            "重新提交下载请求失败 request=%s target=%s type=%s",
            request_id,
            target,
            type(exc).__name__,
        )
        result = {"review_required": True}

    public_result = _public_resubmit_result(
        result,
        source_request_id=request_id,
        target=target,
    )
    if public_result["duplicate"]:
        return api_response(public_result, 409)
    if not public_result["ok"]:
        return api_response(public_result, 502)
    return api_response(public_result)


@router.post("/issues/{request_id}/clear")
def clear_issue(request_id: int, request: Request, data: dict | None = Body(default=None)):
    """仅确认并隐藏待处理告警，不删除任务、文件、请求或日志。"""
    require_api_login(request)
    expected = None
    if data is not None and "expected_revisions" in data:
        try:
            expected = {request_id: _normalize_attention_revisions(data.get("expected_revisions"))}
        except ValueError as exc:
            return api_error(str(exc), 400)
    result = download_requests_repo.clear_download_request_attentions(
        [request_id], batch=False, expected_revisions=expected,
    )
    if result["not_found"] or not any(result.values()):
        return api_error("待处理请求不存在", 404)
    if result["not_attention"]:
        return api_error("告警已变化，请刷新后重新确认" if expected is not None else "该请求当前无需处理", 409)
    return api_response({
        "ok": True,
        "request_id": request_id,
        "already_cleared": bool(result["already_cleared"]),
        "message": "已移出待处理",
    })


def _logs(source: str | None, status: str | None, keyword: str = "",
          page: int = 1, page_size: int = 20):
    result = download_log_page(
        source=source, status=status, keyword=keyword, page=page, page_size=page_size,
    )
    result["items"] = [{
        "id": row["id"],
        "source": row["source"],
        "title": row["title"] or "",
        "path": row["path"] or "",
        "status": row["status"] or "submitted",
        "rss_item_id": row["rss_item_id"],
        "request_id": row["request_id"] if "request_id" in row.keys() else None,
        "backend_task_id": row["backend_task_id"] if "backend_task_id" in row.keys() else "",
        "progress": row["progress"] if "progress" in row.keys() else 0,
        "error": row["error"] if "error" in row.keys() else "",
        "local_import_status": row["local_import_status"],
        "postprocess_issues": row["postprocess_issues"],
        "retry_local_import": row["retry_local_import"],
        "created_at": row["created_at"],
    } for row in result["items"]]
    return result


@router.post("/qb/{action}")
def qb_action(action: str, request: Request, data: dict | None = Body(default=None)):
    require_api_login(request)
    if action not in _QB_ACTIONS:
        return api_error("不支持的操作", 400)
    if not isinstance(data, dict):
        return api_error("请求数据必须是 JSON 对象", 400)
    try:
        hashes = _normalize_qb_hashes(data.get("hashes"))
        expected = data.get("expected_task_revisions")
        if "expected_task_revisions" in data and (
            not isinstance(expected, dict) or expected.keys() != set(hashes)
            or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{64}", value)
                   for value in expected.values())
        ):
            raise ValueError("qB 任务快照须对应全部所选任务")
    except ValueError as exc:
        return api_error(str(exc), 400)
    joined_hashes = "|".join(hashes)
    receipt = {"success": True, "action": action, "accepted": len(hashes)}
    client = None
    try:
        # 安全检查与真实 qB 写请求必须共享同一个跨进程 lease，避免检查后、
        # 请求前本地整理刚好进入文件提交阶段。
        with qb_control_write_lease():
            assert_qb_control_allowed(hashes, operation=action)
            settings = config.get_many(QB_DOWNLOAD_KEYS)
            client = _qb(settings)
            if client is None:
                if expected is not None:
                    raise QBControlStale("qBittorrent 已断开，请刷新后重新确认")
                return api_error("未连接到 qBittorrent", 400)
            observed = None
            if expected is not None:
                profile_revision = qb_profile_revision(settings)
                observed = verify_qb_control_tasks(client, expected, profile_revision=profile_revision)
                if qb_profile_revision(config.get_many(QB_DOWNLOAD_KEYS)) != profile_revision:
                    raise QBControlStale("qBittorrent 配置已变化，请刷新后重新确认")
            if action == "pause":
                client.pause_torrents(joined_hashes)
            elif action == "resume":
                client.resume_torrents(joined_hashes)
            else:
                # 下载页删除始终只移除 qB 任务，不允许客户端请求删除媒体文件。
                receipt["tracking_stopped"] = remove_qb_tasks(client, hashes, observed_tasks=observed)
        return api_response(receipt)
    except QBTaskRemovalUnconfirmed as exc:
        return api_response({"error": str(exc), "tracking_stopped": exc.tracking_stopped}, 502)
    except QBControlSafetyUnavailable as exc:
        return api_error(str(exc), 503)
    except (QBControlConflict, QBControlStale) as exc:
        return api_error(str(exc), 409)
    except Exception as exc:
        logger.error("qB 任务操作失败 action=%s type=%s", action, type(exc).__name__)
        return api_error("连接失败，请检查地址、认证信息和网络", 502)
    finally:
        close_qbittorrent_client(client)


def _batch_owner(request: Request) -> str:
    require_api_login(request)
    username, _ = config.web_credentials()
    session = hashlib.sha256(csrf_token(request).encode()).hexdigest()
    return f"{web_kernel_owner(username)}|browser={session}"


@router.post("/magnets/preview")
def preview_magnets(request: Request, body: dict = Body(...)):
    owner = _batch_owner(request)
    try:
        return api_response(magnet_batch.preview(
            body.get("text", ""), owner=owner, automatic=body.get("automatic", False),
            append_to=body.get("append_to", ""),
        ))
    except ValueError as exc:
        return api_error(str(exc))


@router.post("/magnets/submit")
def submit_magnets(request: Request, body: dict = Body(...)):
    owner = _batch_owner(request)
    try:
        return api_response(magnet_batch.submit(
            body.get("token", ""), owner=owner, target=body.get("target", ""),
            items=body.get("items", []), nsfw_source_id=body.get("nsfw_source_id"),
        ))
    except ValueError as exc:
        return api_error(str(exc))


@router.post("/magnets/cancel")
def cancel_magnets(request: Request, body: dict = Body(...)):
    owner = _batch_owner(request)
    try:
        return api_response(magnet_batch.cancel(body.get("token", ""), owner=owner))
    except ValueError as exc:
        return api_error(str(exc))


_MAX_TORRENT_BYTES = 4 * 1024 * 1024


def _direct_item(url: str, upload: UploadFile | None):
    """Web 直接提交只接受一个 .torrent 种子或一条下载链接，复用 TG 与 Agent 的同一套解析。"""
    from app.indexers.downloads import direct_url_input
    from app.modules.download_dispatcher import torrent_download_input

    if upload is not None and url.strip():
        raise ValueError("一次只能提交一个种子或一条链接")
    if upload is None:
        return direct_url_input(url)
    name = upload.filename or "upload.torrent"
    if not name.lower().endswith(".torrent"):
        raise ValueError("仅支持 .torrent 种子文件")
    data = upload.file.read(_MAX_TORRENT_BYTES + 1)
    if not data or len(data) > _MAX_TORRENT_BYTES:
        raise ValueError("种子文件为空或超过 4 MB")
    return torrent_download_input(name, data)


@router.post("/direct/preview")
def preview_direct_download(request: Request, url: str = Form(""), file: UploadFile | None = File(None)):
    """只读解析种子或链接，返回标题、文件摘要与各下载后端就绪状态；不创建请求。"""
    require_api_login(request)
    from app.indexers.downloads import direct_download_details, download_target_options, download_target_readiness

    try:
        item = _direct_item(url, file)
        details = direct_download_details(item)
    except ValueError as exc:
        return api_error(str(exc), 400)
    backends = download_target_readiness("both")
    return api_response({**details, "backends": backends, "targets": download_target_options(item, backends)})


async def _direct_nsfw_source_id(request: Request, nsfw_source_id: str | None = Form(None)) -> str | None:
    # FastAPI 将空表单字段转为默认值；保留显式空选择，避免误当作普通光鸭目标。
    if nsfw_source_id is None and "nsfw_source_id" in await request.form():
        return ""
    return nsfw_source_id


@router.post("/direct/submit")
def submit_direct_download(request: Request, target: str = Form(""), url: str = Form(""),
                           file: UploadFile | None = File(None), nsfw_source_id: str | None = Depends(_direct_nsfw_source_id),
                           expected_gy_target_dir: str | None = Form(None),
                           expected_target_revision: str | None = Form(None)):
    """创建幂等下载请求并提交到所选后端；与 Agent 的 downloads.submit 共用同一服务。"""
    require_api_login(request)
    from app.indexers import downloads

    try:
        item = _direct_item(url, file)
    except ValueError as exc:
        return api_response({"error": str(exc), "code": "download_not_submitted"}, 400)
    try:
        result = downloads.submit_direct_download(
            item, target, origin="web", nsfw_source_id=nsfw_source_id,
            expected_gy_target_dir=expected_gy_target_dir,
            expected_target_revision=expected_target_revision,
        )
    except downloads.DirectDownloadTargetChanged as exc:
        return api_response({
            "error": str(exc), "code": "download_not_submitted",
            "targets": downloads.download_target_options(item, downloads.download_target_readiness("both")),
        }, 400)
    except downloads.DirectDownloadPreconditionError as exc:
        return api_response({"error": str(exc), "code": "download_not_submitted"}, 400)
    except ValueError as exc:
        return api_error(str(exc), 400)
    return api_response(result)
