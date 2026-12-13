"""日志 API：整理日志、下载日志查询与整理回退。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import StreamingResponse

from app import database as db
from app.logger import get_logger, log_throttled
from app.modules.organize_correction import OrganizeCorrectionService, correction_preview_digest
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError, public_error_message
from app.modules.organize_tasks import get_organize_manager
from app.modules.runtime_log import clear_logs, log_snapshot, read_stream_chunk
from app.web import api_error, require_api_login

logger = get_logger(__name__)
router = APIRouter(prefix="/api/logs")


@router.get("/organize/confirmations")
def organize_confirmations(
    request: Request, batch_id: str = "", task_id: str = "", source: str = "",
    reason: str = "", q: str = "", status: str = "pending", confirmation_ids: str | None = None,
    page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import list_confirmations
    try:
        return list_confirmations(
            batch_id=batch_id, task_id=task_id, source=source, reason=reason, q=q,
            status=status, confirmation_ids=confirmation_ids.split(",") if confirmation_ids is not None else None,
            page=page, page_size=page_size,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/review")
def review_organize_confirmations(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import request_reviews
    try:
        return request_reviews(data.get("confirmation_ids", []))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/query")
def query_organize_confirmations(request: Request, data: dict = Body(...)):
    """冻结千条选择放在请求体，避免 GET URL 长度限制。"""
    require_api_login(request)
    from app.modules.organize_confirmation_batches import list_confirmations
    try:
        return list_confirmations(
            confirmation_ids=data.get("confirmation_ids", []), status=data.get("status", "all"),
            page=data.get("page", 1), page_size=data.get("page_size", 20),
            include_correction_logs=data.get("include_correction_logs", False),
        )
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/selection")
def select_organize_confirmation(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import save_selection
    try:
        return save_selection(data.get("confirmation_id", ""), data.get("candidate_index", -1))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/selection/shared")
def share_organize_confirmation_selection(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import shared_selection
    try:
        return shared_selection(data.get("confirmation_ids", []), data.get("confirmation_id", ""),
                                data.get("tmdb_id", ""), digest=data.get("digest"))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/skip")
def skip_organize_confirmations(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import skip_confirmations
    try:
        return skip_confirmations(data.get("confirmation_ids", []))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/preview")
def preview_organize_confirmations(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import preview_choices
    try:
        return preview_choices(data.get("entries", []))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/confirmations/submit")
def submit_organize_confirmations(request: Request, data: dict = Body(...)):
    require_api_login(request)
    from app.modules.organize_confirmation_batches import submit_choices
    try:
        return submit_choices(data.get("entries", []), data.get("digest", ""))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.get("/runtime")
def runtime_logs(request: Request, lines: int = Query(default=200)):
    require_api_login(request)
    limit = max(1, min(lines, 1000))
    chunk = read_stream_chunk(0, max_bytes=4 * 1024 * 1024, max_events=limit, visible_tail=True)
    mtime_ns, _size = log_snapshot()
    return {
        "lines": [event.line for event in chunk.events],
        "source": "app.log",
        "mtime_ns": mtime_ns,
        "reset_reason": chunk.reset_reason,
        "notice": "--- 历史日志过长，已截取最近片段 ---" if chunk.reset_reason == "tail_rebase" else "",
        # 使用最后一条完整物理行的游标，避免初次加载时跳过尚未写完的日志行。
        "offset": chunk.offset,
        "stream_id": chunk.stream_id,
        "checkpoint": chunk.checkpoint,
        "generation": chunk.generation,
    }


@router.delete("/runtime")
def clear_runtime_logs(request: Request):
    """清空真实运行日志并返回清空后的流游标基线。"""
    require_api_login(request)
    try:
        generation, offset, stream_id, checkpoint = clear_logs()
        return {
            "success": True,
            "message": "实时日志已清空",
            "offset": offset,
            "stream_id": stream_id,
            "checkpoint": checkpoint,
            "generation": generation,
        }
    except Exception as exc:
        logger.error("清空实时日志失败 type=%s", type(exc).__name__)
        return api_error("清空实时日志失败", 500)


@router.get("/runtime/stream")
async def runtime_log_stream(
    request: Request,
    offset: int = Query(default=0),
    stream_id: str = Query(default="", max_length=128),
    checkpoint: str = Query(default="", max_length=128),
    generation: int | None = Query(default=None, ge=0),
):
    require_api_login(request)
    start_offset = max(0, (offset or 0))
    start_stream_id = (stream_id or "").strip()
    start_checkpoint = (checkpoint or "").strip()
    start_generation = generation

    async def events():
        current = start_offset
        current_stream_id = start_stream_id
        current_checkpoint = start_checkpoint
        current_generation = start_generation
        last_heartbeat = time.monotonic()
        consecutive_errors = 0
        while not await request.is_disconnected():
            try:
                generation_before_read = current_generation
                chunk = await asyncio.to_thread(
                    read_stream_chunk,
                    current,
                    expected_stream_id=current_stream_id,
                    expected_checkpoint=current_checkpoint,
                    expected_generation=current_generation,
                )
                if (
                    generation_before_read is not None
                    and chunk.generation != generation_before_read
                ):
                    current = chunk.offset
                    current_stream_id = chunk.stream_id
                    current_checkpoint = chunk.checkpoint
                    current_generation = chunk.generation
                last_delivered_offset = chunk.reset_offset
                if chunk.reset_reason:
                    reset_payload = {
                        "reason": chunk.reset_reason,
                        "offset": chunk.reset_offset,
                        "stream_id": chunk.stream_id,
                        "checkpoint": chunk.reset_checkpoint,
                        "generation": chunk.generation,
                    }
                    if chunk.reset_reason == "line_truncated" and chunk.events:
                        reset_payload["notice"] = chunk.events[0].line
                    payload = json.dumps(reset_payload, ensure_ascii=False)
                    yield f"event: reset\ndata: {payload}\n\n"
                for item in chunk.events:
                    if (
                        chunk.reset_reason == "line_truncated"
                        and item.offset == chunk.reset_offset
                    ):
                        continue
                    payload = json.dumps(
                        {
                            "line": item.line,
                            "offset": item.offset,
                            "stream_id": chunk.stream_id,
                            "checkpoint": item.checkpoint,
                            "generation": chunk.generation,
                        },
                        ensure_ascii=False,
                    )
                    yield f"event: log\ndata: {payload}\n\n"
                    last_delivered_offset = item.offset
                if chunk.offset != last_delivered_offset:
                    payload = json.dumps(
                        {
                            "offset": chunk.offset,
                            "stream_id": chunk.stream_id,
                            "checkpoint": chunk.checkpoint,
                            "generation": chunk.generation,
                        },
                        ensure_ascii=False,
                    )
                    yield f"event: cursor\ndata: {payload}\n\n"
                current = chunk.offset
                current_stream_id = chunk.stream_id
                current_checkpoint = chunk.checkpoint
                current_generation = chunk.generation
                consecutive_errors = 0
                now = time.monotonic()
                if now - last_heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    last_heartbeat = now
            except Exception as exc:
                consecutive_errors += 1
                log_throttled(
                    logger,
                    logging.ERROR,
                    f"runtime-log-stream:{type(exc).__name__}",
                    "实时日志流读取失败 type=%s",
                    type(exc).__name__,
                )
                payload = json.dumps({"message": "实时日志读取暂时失败"}, ensure_ascii=False)
                yield f"event: error\ndata: {payload}\n\n"
                if consecutive_errors >= 3:
                    return
            await asyncio.sleep(min(5.0, 0.75 * max(1, consecutive_errors)))

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/overview")
def overview(request: Request):
    require_api_login(request)
    try:
        return {
            "organize": db.count_logs_by_status("organize_log"),
            "timeline": db.count_organize_timeline_by_status(owner="admin"),
        }
    except Exception as exc:
        logger.error("日志概览失败 type=%s", type(exc).__name__)
        return api_error(str(exc), 500)


@router.get("/organize")
def organize_logs(
    request: Request,
    status: str | None = Query(default=None),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    require_api_login(request)
    keyword = q.strip()
    normalized_status = status or None
    total = db.count_organize_logs(status=normalized_status, keyword=keyword)
    pages = (total + page_size - 1) // page_size if total else 0
    rows = db.list_organize_logs(
        status=normalized_status,
        keyword=keyword,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    items = [{
        "id": row["id"],
        "source": row["source"],
        "original_path": row["original_path"],
        "original_name": row["original_name"] or "",
        "new_path": row["new_path"],
        "current_name": row["current_name"] or "",
        "file_id": row["file_id"] or "",
        "status": row["status"],
        "tmdb_id": row["tmdb_id"] or "",
        "provider": row["provider"] or "",
        "external_id": row["external_id"] or "",
        "media_type": row["media_type"] or "",
        "legacy_incomplete": bool(row["legacy_incomplete"]),
        "confirmation_actor": row["confirmation_actor"] or "",
        "version": int(row["version"] or 1),
        "error": row["error"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
    } for row in rows]
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
    }


@router.get("/organize/timeline")
def organize_timeline(
    request: Request,
    origin: str = Query(default="all"),
    status: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """汇总光鸭与本地整理记录；写操作仍严格保留在各自执行链路。"""
    require_api_login(request)
    try:
        total = db.count_organize_timeline(
            owner="admin", origin=origin, status=status, keyword=q.strip(),
        )
        pages = (total + page_size - 1) // page_size if total else 0
        rows = db.list_organize_timeline(
            owner="admin", origin=origin, status=status, keyword=q.strip(),
            limit=page_size, offset=(page - 1) * page_size,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)

    items = []
    for row in rows:
        row_origin = row["origin"]
        original_path = row["original_path"] or ""
        original_name = row["original_name"] or ""
        if row_origin == "local" and not original_name:
            original_name = Path(original_path).name
        items.append({
            "record_key": f"{row_origin}:{row['id']}",
            "id": row["id"],
            "origin": row_origin,
            "origin_label": "光鸭" if row_origin == "guangya" else "本地",
            "source_label": row["source_label"] or ("光鸭云盘" if row_origin == "guangya" else "本地媒体"),
            "raw_status": row["raw_status"],
            "status": row["status"],
            "original_path": original_path,
            "original_name": original_name,
            "new_path": row["new_path"] or "",
            "current_name": row["current_name"] or "",
            "title": row["title"] or "",
            "tmdb_id": row["tmdb_id"] or "",
            "provider": row["provider"] or "",
            "external_id": row["external_id"] or "",
            "media_type": row["media_type"] or "",
            "trigger": row["trigger"] or "",
            "error": row["error"] or "",
            "warning": row["warning"] or "",
            "legacy_incomplete": bool(row["legacy_incomplete"]),
            "confirmation_actor": row["confirmation_actor"] or "",
            "version": int(row["version"] or 1),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"] or row["created_at"],
            "completed_at": row["completed_at"] or "",
            "actions": {
                "detail": row_origin == "guangya",
                # 未识别记录也可选择纠偏；各动作仍由完整快照与状态预检裁决。
                "batch": row_origin == "guangya",
            },
        })
    return {
        "items": items, "page": page, "page_size": page_size,
        "total": total, "pages": pages,
    }


@router.delete("/organize")
def clear_organize_log_records(request: Request, data: dict | None = Body(default=None)):
    """按当前时间线筛选清理记录；不执行任何媒体文件删除。"""
    require_api_login(request)
    data = data or {}
    if str(data.get("confirm") or "") != "CLEAR":
        return api_error("请输入 CLEAR 确认清理整理记录", 400)
    origin = data.get("origin", "all")
    status = data.get("status", "")
    keyword = data.get("q", "")
    if not all(isinstance(value, str) for value in (origin, status, keyword)):
        return api_error("整理来源、状态和关键词必须是字符串", 400)
    keyword = keyword.strip()
    try:
        result = db.clear_organize_logs(
            owner="admin", origin=origin, status=status, keyword=keyword,
        )
        return {
            **result,
            "success": True,
            "origin": origin,
            "status": status,
            "q": keyword,
            "message": (
                f"已按当前筛选清理 {result['deleted']} 条整理记录"
                f"，保留 {result['skipped_busy']} 条运行中/待确认或关联记录"
                "；未删除任何云端或本地媒体文件"
            ),
        }
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("清理整理日志失败 type=%s", type(exc).__name__)
        return api_error("清理整理日志失败", 500)


@router.get("/organize/{log_id}")
def organize_log_detail(log_id: int, request: Request, confirmation_id: str = ""):
    require_api_login(request)
    service = OrganizeCorrectionService()
    try:
        confirmation_id = _optional_confirmation_id({"confirmation_id": confirmation_id})
        return service.detail(log_id, confirmation_id=confirmation_id) if confirmation_id else service.detail(log_id)
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except Exception as exc:
        logger.error("整理日志详情失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error("整理日志详情读取失败", 500)
    finally:
        service.close()


@router.post("/organize/{log_id}/recognition/search")
def organize_recognition_search(log_id: int, request: Request,
                                 data: dict | None = Body(default=None)):
    """按日志来源选择 TMDB 或 MetaTube；成人来源不会回退普通识别。"""
    require_api_login(request)
    data = data or {}
    media_type = str(data.get("media_type") or "").strip()
    if media_type and media_type not in {"movie", "tv"}:
        return api_error("media_type 仅支持 movie 或 tv", 400)
    service = OrganizeCorrectionService()
    try:
        confirmation_id = _optional_confirmation_id(data)
        return {
            "candidates": service.search_candidates(
                log_id, str(data.get("query") or "").strip(),
                str(data.get("year") or "").strip(), media_type,
                **({"confirmation_id": confirmation_id} if confirmation_id else {}),
            )
        }
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("整理日志识别搜索失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 502)
    finally:
        service.close()


def _optional_confirmation_id(data: dict) -> str:
    value = data.get("confirmation_id", "")
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("待确认组 ID 无效")
    return value.strip()


def _optional_position(data: dict, key: str, *, minimum: int) -> int | None:
    raw = data.get(key)
    if raw is None or str(raw).strip() == "":
        return None
    label = "季号" if key == "season" else "集号"
    if isinstance(raw, bool):
        raise ValueError(f"{label}必须是整数")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是整数")
    if value < minimum or value > 999:
        raise ValueError(f"{label}范围必须为 {minimum}-999")
    return value


def _reorganize_candidate(data: dict) -> dict:
    tmdb_id = str(data.get("tmdb_id") or "").strip()
    provider = str(data.get("provider") or ("tmdb" if tmdb_id else "")).strip().lower()
    external_id = str(data.get("external_id") or tmdb_id).strip()
    media_type = str(data.get("media_type") or "").strip()
    if provider not in {"tmdb", "metatube", "clean_title"} or not external_id or media_type not in {"movie", "tv"}:
        raise ValueError("请选择有效的媒体候选")
    confirmation_id = _optional_confirmation_id(data)
    return {
        "tmdb_id": tmdb_id, "media_type": media_type, "provider": provider, "external_id": external_id,
        "title": str(data.get("title") or "").strip(), "year": str(data.get("year") or "").strip(),
        "season": _optional_position(data, "season", minimum=0),
        "episode": _optional_position(data, "episode", minimum=1),
        **({"confirmation_id": confirmation_id} if confirmation_id else {}),
    }


@router.post("/organize/{log_id}/reorganize/preview")
def preview_reorganize(log_id: int, request: Request,
                       data: dict | None = Body(default=None)):
    require_api_login(request)
    service = OrganizeCorrectionService()
    try:
        preview = service.preview_reorganize(log_id, **_reorganize_candidate(data or {}))
        return {**preview, "preview_digest": correction_preview_digest(preview)}
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("整理纠偏预览失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 502)
    finally:
        service.close()


def _operation_payload(data: dict) -> tuple[str, int]:
    token = str(data.get("operation_token") or "").strip()
    if not token:
        raise ValueError("缺少操作令牌")
    try:
        raw_version: Any = data.get("expected_version")
        version = int(raw_version)
    except (TypeError, ValueError):
        raise ValueError("缺少有效的日志版本")
    return token, version


def _batch_operation_payload(data: dict) -> tuple[str, list[dict]]:
    action = str(data.get("action") or "").strip()
    if action not in {"reorganize", "revert", "delete"}:
        raise ValueError("批量操作仅支持 reorganize、revert 或 delete")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError("缺少批量日志列表")
    entries: list[dict] = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("批量日志参数格式错误")
        token, version = _operation_payload(raw)
        try:
            raw_id: Any = raw.get("log_id")
            log_id = int(raw_id)
        except (TypeError, ValueError):
            raise ValueError("批量日志 ID 无效")
        entries.append({
            "log_id": log_id,
            "expected_version": version,
            "operation_token": token,
            **({"confirmation_id": confirmation_id}
               if action == "reorganize" and (confirmation_id := _optional_confirmation_id(raw)) else {}),
        })
    return action, entries


def _closing_operation(service: OrganizeCorrectionService, callback):
    """把纠偏服务所有权交给后台回调，并在任意终态释放内部客户端。"""
    def run():
        try:
            return callback()
        finally:
            service.close()

    return run


@router.post("/organize/batch/skip")
def skip_organize_logs(request: Request, data: dict = Body(...)):
    """跳过所选待确认日志所属的确认组；文件保持原位，日志标记为跳过。"""
    require_api_login(request)
    from app.modules.organize_confirmation_batches import skip_logs
    try:
        return skip_logs(data.get("log_ids", []))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.post("/organize/batch/preview")
def preview_organize_batch(request: Request, data: dict | None = Body(default=None)):
    require_api_login(request)
    service = None
    try:
        data = data or {}
        action, entries = _batch_operation_payload(data)
        if action != "reorganize":
            raise ValueError("批量预览仅用于纠正识别")
        service = OrganizeCorrectionService()
        return service.preview_batch(entries, data.get("candidate"))
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("批量纠正预览失败 type=%s", type(exc).__name__)
        return api_error("批量纠正预览失败，请稍后重试", 409)
    finally:
        if service is not None:
            service.close()


@router.post("/organize/batch")
def run_organize_batch(request: Request, data: dict | None = Body(default=None)):
    """对明确候选执行批量纠正，或按既有契约执行回退/删除。"""
    require_api_login(request)
    data = data or {}
    service = None
    transferred = False
    try:
        action, entries = _batch_operation_payload(data)
        confirm_text = str(data.get("confirm") or "")
        if action == "delete" and confirm_text != "DELETE":
            return api_error("请输入 DELETE 确认批量移入光鸭回收站", 400)
        service = OrganizeCorrectionService()
        candidate = data.get("candidate")
        preview_digest = str(data.get("preview_digest") or "")
        if action == "reorganize":
            preview = service.preview_batch(entries, candidate)
            if not preview["can_execute"] or not preview_digest or preview_digest != preview["preview_digest"]:
                raise ValueError("批量预览已失效或存在错误，请重新预览并确认")
        else:
            service.validate_batch([entry["log_id"] for entry in entries], action)
        if not service.client.logged_in:
            return api_error("光鸭未登录，无法执行批量操作", 503)
        labels = {
            "reorganize": "批量纠正识别",
            "revert": "剧集批量回退",
            "delete": "批量移入光鸭回收站",
        }
        result = get_organize_manager().start_operation(
            labels[action], f"{len(entries)} 条整理日志",
            _closing_operation(
                service,
                lambda: service.run_batch(
                    action, entries, confirm_text, candidate=candidate, preview_digest=preview_digest,
                ),
            ),
        )
        if not result["ok"]:
            return api_error(result["error"], 409)
        transferred = True
        return {**result, "action": action, "count": len(entries)}
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("批量操作提交失败 type=%s", type(exc).__name__)
        return api_error(str(exc), 409)
    finally:
        if service is not None and not transferred:
            service.close()


@router.post("/organize/{log_id}/reorganize")
def run_reorganize(log_id: int, request: Request,
                   data: dict | None = Body(default=None)):
    require_api_login(request)
    data = data or {}
    service = None
    try:
        token, version = _operation_payload(data)
        candidate = _reorganize_candidate(data)
        digest = data.get("preview_digest")
        if not isinstance(digest, str) or not digest:
            raise DirectoryScrapeConflictError("缺少整理预览确认，请重新预览后再执行")
        service = OrganizeCorrectionService()
        preview = service.preview_reorganize(log_id, **candidate)
        if version != preview["version"] or digest != correction_preview_digest(preview):
            raise DirectoryScrapeConflictError("整理预览已变化，请重新预览后再执行")
        if not service.client.logged_in:
            return api_error("光鸭未登录，无法重新整理", 503)
        result = service.submit_reorganize(
            preview, token, confirmation_actor="human",
            **({"confirmation_id": candidate["confirmation_id"]} if "confirmation_id" in candidate else {}),
        )
        if not result["ok"]:
            return api_error(result["error"], 409)
        return {**result, "operation_token": token}
    except DirectoryScrapeConflictError as exc:
        return api_error(public_error_message(exc), exc.status_code)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("重新整理提交失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 409)
    finally:
        if service is not None:
            service.close()


@router.post("/organize/{log_id}/return-to-source")
def return_to_source(log_id: int, request: Request,
                     data: dict | None = Body(default=None)):
    require_api_login(request)
    data = data or {}
    service = None
    transferred = False
    try:
        token, version = _operation_payload(data)
        service = OrganizeCorrectionService()
        detail = service.detail(log_id)
        if not detail["allowed_actions"]["return_to_source"]:
            return api_error(detail.get("safety_notice") or "当前状态不能送回源目录", 400)
        if not service.client.logged_in:
            return api_error("光鸭未登录，无法送回源目录", 503)
        result = get_organize_manager().start_operation(
            "送回源目录", f"日志 {log_id}",
            _closing_operation(
                service,
                lambda: service.return_to_source(log_id, token, version),
            ),
        )
        if not result["ok"]:
            return api_error(result["error"], 409)
        transferred = True
        return {**result, "operation_token": token}
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("送回源目录提交失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 409)
    finally:
        if service is not None and not transferred:
            service.close()


@router.post("/organize/{log_id}/revert")
def revert_organize(log_id: int, request: Request,
                    data: dict | None = Body(default=None)):
    """按持久化操作步骤回退最近一次重整；不再从路径猜测原文件名。"""
    require_api_login(request)
    data = data or {}
    service = None
    transferred = False
    try:
        token, version = _operation_payload(data)
        service = OrganizeCorrectionService()
        detail = service.detail(log_id)
        if not detail["allowed_actions"]["revert"]:
            return api_error("没有可安全回退的最近操作", 400)
        if not service.client.logged_in:
            return api_error("光鸭未登录，无法回退", 503)
        result = get_organize_manager().start_operation(
            "回退最近操作", f"日志 {log_id}",
            _closing_operation(
                service,
                lambda: service.revert_latest(log_id, token, version),
            ),
        )
        if not result["ok"]:
            return api_error(result["error"], 409)
        transferred = True
        return {**result, "operation_token": token}
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("回退整理提交失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 409)
    finally:
        if service is not None and not transferred:
            service.close()


@router.delete("/organize/{log_id}")
def delete_organize_group(log_id: int, request: Request,
                          data: dict | None = Body(default=None)):
    require_api_login(request)
    data = data or {}
    service = None
    transferred = False
    try:
        token, version = _operation_payload(data)
        service = OrganizeCorrectionService()
        if str(data.get("confirm") or "") != "DELETE":
            return api_error("请输入 DELETE 确认移入光鸭回收站", 400)
        detail = service.detail(log_id)
        if not detail["allowed_actions"]["delete"]:
            return api_error(detail.get("safety_notice") or "当前状态不能删除", 400)
        if not service.client.logged_in:
            return api_error("光鸭未登录，无法删除", 503)
        result = get_organize_manager().start_operation(
            "删除媒体组", f"日志 {log_id}",
            _closing_operation(
                service,
                lambda: service.delete_group(
                    log_id, token, version, str(data.get("confirm") or "")
                ),
            ),
        )
        if not result["ok"]:
            return api_error(result["error"], 409)
        transferred = True
        return {**result, "operation_token": token}
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error("删除媒体组提交失败 log=%s type=%s", log_id, type(exc).__name__)
        return api_error(str(exc), 409)
    finally:
        if service is not None and not transferred:
            service.close()
