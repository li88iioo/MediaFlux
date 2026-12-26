"""STRM 调度 API：状态、历史、cron 校验、手动触发、启停。"""
from __future__ import annotations

import re
from secrets import compare_digest
from time import time
from typing import Annotated

from fastapi import APIRouter, Body, Query, Request
from starlette.concurrency import run_in_threadpool

from app import config
from app.defaults import DEFAULT_SCHEDULE_CRON
from app import database as db
from app.logger import get_logger
from app.modules.feature_config import normalize_boolean
from app.modules.schedule_cron import INVALID_CRON, next_cron_run
from app.modules.scheduler import STRMScheduler, get_scheduler, strm_run_detail, strm_run_history_page
from app.modules.strm import retry_all_strm_failures, retry_strm_failures
from app.modules.web_secret import signed_context_fingerprint
from app.repositories import strm as strm_repo
from app.web import api_error, api_response, config_write_api_error, require_api_login

router = APIRouter(prefix="/api/strm")
logger = get_logger(__name__)


_MAX_DIAGNOSTIC_CLEANUP_IDS = 100
_CLEANUP_CONFIRMATION = "CLEAN TEST INDEX"
_RUN_CLEAR_SNAPSHOT_TTL = 600
_RUN_CLEAR_SNAPSHOT = re.compile(r"([0-9a-f]{8,12})\.([0-9a-f]{32})\.([0-9a-f]{32})")


@router.get("/base-url-candidates")
def base_url_candidates(request: Request):
    """返回 STRM 播放地址候选，不探测外部目标也不修改配置。"""
    require_api_login(request)
    from app.modules.network_addresses import build_lan_url_candidates

    payload = build_lan_url_candidates(
        bind_host=config.get("WEB_HOST", "127.0.0.1"),
        port=config.flask_port(),
    )
    payload["configured"] = config.get("GY_STRM_BASE_URL", "").strip().rstrip("/")
    return api_response(payload)


@router.get("/index-diagnostics")
def index_diagnostics(request: Request):
    require_api_login(request)
    try:
        return api_response(
            db.list_strm_index_diagnostics(config.get("STRM_ROOT", ""))
        )
    except Exception as exc:
        logger.error("STRM 索引诊断失败 type=%s", type(exc).__name__)
        return api_error("STRM 索引诊断失败", 500)


@router.post("/index-diagnostics/cleanup")
def cleanup_index_diagnostics(request: Request, data: dict = Body(...)):
    require_api_login(request)
    if set(data) != {"confirm", "ids"}:
        return api_error("请求必须仅包含 confirm 和 ids", 400)
    if data.get("confirm") != _CLEANUP_CONFIRMATION:
        return api_error("确认文本无效", 400)
    ids = data.get("ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= _MAX_DIAGNOSTIC_CLEANUP_IDS:
        return api_error("ids 必须是包含 1-100 项的数组", 400)
    if any(
        isinstance(item, bool) or not isinstance(item, int) or item <= 0
        for item in ids
    ):
        return api_error("ids 只能包含正整数", 400)
    try:
        deleted = db.delete_confirmed_test_strm_indexes(ids)
        diagnostics = db.list_strm_index_diagnostics(config.get("STRM_ROOT", ""))
    except ValueError:
        return api_error("请求包含非确认测试索引，未执行清理", 409)
    except Exception as exc:
        logger.error("STRM 测试索引清理失败 type=%s", type(exc).__name__)
        return api_error("STRM 测试索引清理失败", 500)
    return api_response({"deleted": deleted, "diagnostics": diagnostics})


@router.get("/failures")
def failures(
    request: Request,
    source_id: str = "",
    action: str = "",
    status: str = "open",
    page: int = 1,
    page_size: int = 120,
):
    require_api_login(request)
    if action not in {"", "generate", "metadata"}:
        return api_error("action 只能是 generate 或 metadata", 400)
    if status not in {"open", "resolved", "all"}:
        return api_error("status 只能是 open、resolved 或 all", 400)
    current_page = max(1, (page or 1))
    size = max(1, min((page_size or 120), 500))
    offset = (current_page - 1) * size

    total = db.count_strm_failures(
        status=status, source_id=source_id.strip(), action=action
    )
    total_pages = max(1, (total + size - 1) // size) if total > 0 else 1

    rows = db.list_strm_failures(
        status=status,
        source_id=source_id.strip(),
        action=action,
        limit=size,
        offset=offset,
    )
    return api_response({
        "items": [dict(row) for row in rows],
        "summary": db.summarize_strm_failures(),
        "pagination": {
            "page": current_page,
            "page_size": size,
            "total": total,
            "total_pages": total_pages,
        },
    })


@router.post("/failures/retry")
def retry_failures(request: Request, data: dict = Body(...)):
    require_api_login(request)
    allowed = {"ids", "all", "source_id", "action"}
    if not set(data).issubset(allowed):
        return api_error("请求包含不支持的字段", 400)
    action = str(data.get("action") or "")
    source_id = str(data.get("source_id") or "").strip()
    if action not in {"", "generate", "metadata"}:
        return api_error("action 只能是 generate 或 metadata", 400)

    retry_all = data.get("all") is True
    if retry_all:
        if "ids" in data:
            return api_error("all 与 ids 不能同时提交", 400)
        result = retry_all_strm_failures(source_id, action, "web")
    else:
        ids = data.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100:
            return api_error("ids 必须是包含 1-100 项的数组", 400)
        if any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0
            for item in ids
        ):
            return api_error("ids 只能包含正整数", 400)
        result = retry_strm_failures(list(dict.fromkeys(ids)), "web")

    if not result.get("ok", True):
        error = str(result.get("error") or "STRM 重试失败")
        return api_error(error, 409 if "正在运行" in error else 400)
    result["remaining"] = db.count_strm_failures(
        status="open", source_id=source_id, action=action
    )
    result["failures"] = {
        "items": [dict(row) for row in db.list_strm_failures(status="open", limit=500)],
        "summary": db.summarize_strm_failures(),
    }
    return api_response(result)


@router.post("/failures/clear")
def clear_failures(request: Request, data: dict = Body(...)):
    require_api_login(request)
    allowed = {"ids", "all", "source_id", "action", "status"}
    if not set(data).issubset(allowed):
        return api_error("请求包含不支持的字段", 400)
    action = str(data.get("action") or "")
    source_id = str(data.get("source_id") or "").strip()
    status = str(data.get("status") or "")
    if action not in {"", "generate", "metadata"}:
        return api_error("action 只能是 generate 或 metadata", 400)
    if status not in {"", "open", "resolved", "all"}:
        return api_error("status 只能是 open、resolved 或 all", 400)

    clear_all = data.get("all") is True
    ids = data.get("ids")
    if clear_all:
        if ids is not None:
            return api_error("all 与 ids 不能同时提交", 400)
        deleted = db.delete_strm_failures(
            all_items=True, source_id=source_id, action=action, status=status
        )
    else:
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
            return api_error("ids 必须是包含 1-500 项的数组", 400)
        if any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0
            for item in ids
        ):
            return api_error("ids 只能包含正整数", 400)
        deleted = db.delete_strm_failures(ids=ids)

    return api_response({
        "ok": True,
        "deleted": deleted,
        "summary": db.summarize_strm_failures(),
    })


@router.get("/schedule")
def schedule_status(request: Request):
    require_api_login(request)
    return api_response(get_scheduler().status())


@router.put("/schedule")
def update_schedule(request: Request, data: dict = Body(...)):
    require_api_login(request)
    cron_expr = str(data.get("cron", DEFAULT_SCHEDULE_CRON)).strip()
    if next_cron_run(cron_expr) is None:
        return api_error(INVALID_CRON, 400)
    try:
        updates = {
            "STRM_SCHEDULE_ENABLED": normalize_boolean("enabled", data.get("enabled") or False),
            "STRM_SCHEDULE_CRON": cron_expr,
        }
        if "notify_enabled" in data:
            updates["STRM_NOTIFY_ENABLED"] = normalize_boolean("notify_enabled", data["notify_enabled"] or False)
        config.set_and_save(updates)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except (config.AtomicPublishError, OSError) as exc:
        return config_write_api_error(
            exc,
            logger=logger,
            operation="save_strm_schedule",
        )
    get_scheduler().reload()
    return api_response({"success": True, "status": get_scheduler().status()})


@router.post("/schedule/validate")
def validate_schedule(request: Request, data: dict = Body(...)):
    require_api_login(request)
    expr = str(data.get("cron", "")).strip()
    next_run = next_cron_run(expr)
    return api_response({"valid": next_run is not None,
                         "next_run": next_run.strftime("%Y-%m-%d %H:%M:%S") if next_run else ""})


@router.post("/run/fast")
def run_fast_now(request: Request):
    require_api_login(request)
    config_error = get_scheduler().validate_config()
    if config_error:
        return api_error(config_error, 400)
    result = get_scheduler().trigger("manual", sync_mode="fast")
    return api_response(result, 202 if result.get("ok") else 409)


@router.post("/run/full")
def run_full_now(request: Request):
    require_api_login(request)
    config_error = get_scheduler().validate_config()
    if config_error:
        return api_error(config_error, 400)
    result = get_scheduler().trigger("manual", sync_mode="full", force_full=True)
    return api_response(result, 202 if result.get("ok") else 409)


@router.get("/runs")
def runs(
    request: Request,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
):
    require_api_login(request)
    if limit is not None or offset is not None:
        page = strm_run_history_page(limit=limit or 6, offset=offset or 0)
        issued_at = f"{int(time()):x}"
        digest = page.pop("clear_digest")
        page["clear_snapshot"] = f"{issued_at}.{digest}.{_run_clear_signature(issued_at, digest)}"
        return api_response(page)
    rows = db.list_task_runs("strm_sync", limit=30)
    return api_response([STRMScheduler.run_record(row) for row in rows])


def _run_clear_signature(issued_at: str, digest: str) -> str:
    return signed_context_fingerprint((issued_at, digest), domain="strm-web-run-history-clear-v1")[:32]


@router.post("/runs/clear")
async def clear_runs(request: Request):
    require_api_login(request)
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return api_error("请求必须是 JSON 对象", 400)
    if not isinstance(data, dict) or data.get("confirm") is not True:
        return api_error("请明确确认清除运行历史", 400)
    if set(data) == {"confirm", "run_id"}:
        run_id = data["run_id"]
        if type(run_id) is not int or not 0 < run_id < 2**63:
            return api_error("同步运行编号无效", 400)
        cleared = await run_in_threadpool(strm_repo.clear_strm_web_run_history, run_id=run_id)
    elif set(data) == {"confirm", "all", "snapshot"} and data["all"] is True:
        snapshot = data["snapshot"]
        match = _RUN_CLEAR_SNAPSHOT.fullmatch(snapshot) if isinstance(snapshot, str) else None
        if match is None:
            return api_error("清空快照无效，请刷新运行历史", 400)
        issued_at, digest, signature = match.groups()
        if not compare_digest(signature, _run_clear_signature(issued_at, digest)):
            return api_error("清空快照无效，请刷新运行历史", 400)
        if not 0 <= int(time()) - int(issued_at, 16) < _RUN_CLEAR_SNAPSHOT_TTL:
            return api_error("清空快照已过期，请刷新运行历史", 409)
        cleared = await run_in_threadpool(strm_repo.clear_strm_web_run_history, expected_digest=digest)
    else:
        return api_error("请选择单条清除或确认清空", 400)
    if cleared is None:
        return api_error("未找到对应的 STRM 同步记录", 404)
    if not cleared:
        return api_error("记录当前无法清除或可清除范围已变化，请刷新运行历史", 409)
    return api_response({"cleared": cleared})


@router.get("/run-detail")
def run_detail(request: Request, run_id: str | None = None):
    require_api_login(request)
    if run_id is not None and (
        not run_id.isascii() or not run_id.isdecimal() or len(run_id) > 19 or not 0 < int(run_id) < 2**63
    ):
        return api_error("同步运行编号无效", 400)
    detail = strm_run_detail(int(run_id) if run_id is not None else None)
    if detail is None:
        return api_error("未找到对应的 STRM 同步记录", 404)
    return api_response(detail)


def _metadata_owner(request: Request) -> str:
    from app.web import csrf_token

    # Web 确认绑定当前已登录浏览器会话；凭证本身由服务端密钥签名。
    return "strm-web:" + csrf_token(request)


@router.get("/metadata/status")
def metadata_status(request: Request):
    require_api_login(request)
    from app.modules.strm_metadata_management import metadata_status as get_status

    return api_response(get_status())


@router.post("/metadata/cancel-pending/preview")
def metadata_cancel_preview(request: Request, data: Annotated[dict, Body()]):
    require_api_login(request)
    if data:
        return api_error("该操作不接受额外参数", 400)
    from app.modules.strm_metadata_management import prepare_backlog_cancel

    try:
        preview, token = prepare_backlog_cancel(_metadata_owner(request))
        return api_response({"preview": preview, "confirmation_token": token})
    except ValueError as exc:
        return api_error(str(exc), 409)


@router.post("/metadata/cancel-pending")
def metadata_cancel_pending(request: Request, data: Annotated[dict, Body()]):
    require_api_login(request)
    if set(data) != {"confirmation_token", "confirm"} or data.get("confirm") is not True:
        return api_error("需要确认及预览凭证", 400)
    from app.modules.strm_metadata_management import cancel_backlog_confirmed

    try:
        return api_response(cancel_backlog_confirmed(data["confirmation_token"], _metadata_owner(request)))
    except ValueError as exc:
        return api_error(str(exc), 409)
