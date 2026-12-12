"""本地整理文件事实投影；任务结束并不等于本次归档了视频。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

LOCAL_PREVIEW_WARNING = "仅预览模式：未移动文件"
LOCAL_CONFLICT_SKIP_PREFIX = "按冲突策略保留现有文件，跳过 "
LOCAL_REFRESH_NO_TARGET = "媒体库刷新未入队：无可用刷新目标"
QB_REMOVAL_UNCONFIRMED = "qB 任务移除已受理，尚未确认种子已离开列表，请稍后核对"
QB_CLEANUP_WARNING = (
    "qB 任务移除失败，请在 qB 中核对原种子、状态和文件路径，"
    "确认原任务已完成且暂停后可手动移除并保留文件"
)
LOCAL_REFRESH_LABELS = {
    "completed": "刷新完成 🎯",
    "queued": "已排队（合并刷新） ⏳",
    "failed": "刷新失败（需处理） ❌",
    "skipped": "未入队",
}


def _field(value: Any, name: str, default: Any = "") -> Any:
    try:
        return value[name]
    except (KeyError, IndexError, TypeError):
        return getattr(value, name, default)


def _basename(value: Any) -> str:
    # 本地任务也可能来自 Windows 下载器；不把源目录或控制字符带到通知。
    text = str(value or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return " ".join(text.split())[:255]


def local_media_task_outcome(task: Any, items: Iterable[Any]) -> dict[str, Any]:
    """共享给通知和 Agent 的有限文件事实，不含 ID、路径、哈希或原始错误。"""
    videos = [item for item in items if _field(item, "role") == "video"]
    names = list(
        dict.fromkeys(_basename(_field(item, "source_path")) for item in videos)
    )
    status = str(_field(task, "status"))
    preview_only = LOCAL_PREVIEW_WARNING in str(_field(task, "warning"))
    archived = skipped = already_in_place = 0
    if status == "completed" and not preview_only:
        for item in videos:
            action = _field(item, "action")
            if action in {"move", "replace"}:
                archived += 1
            elif action == "skip":
                source = _field(item, "source_path")
                if source and source == _field(item, "target_path"):
                    already_in_place += 1
                else:
                    skipped += 1
    unknown = len(videos) - archived - skipped - already_in_place
    if preview_only:
        outcome = "preview_only"
    elif status != "completed":
        outcome = "pending" if status not in {"failed", "cancelled"} else status
    elif not videos or unknown:
        outcome = "unknown" if not (archived or skipped or already_in_place) else "partial"
    elif skipped == len(videos):
        outcome = "conflict_skipped"
    elif archived == len(videos):
        outcome = "archived"
    elif already_in_place == len(videos):
        outcome = "already_in_place"
    else:
        outcome = "partial"
    return {
        "original_filename": _basename(_field(task, "content_path")),
        "file_names": [name for name in names[:20] if name],
        "file_names_truncated": len(names) > 20,
        "file_outcome": outcome,
        "video_count": len(videos),
        "archived_video_count": archived,
        "skipped_video_count": skipped,
        "already_in_place_video_count": already_in_place,
        "unknown_video_count": unknown,
        "created_at": str(_field(task, "created_at")),
        "updated_at": str(_field(task, "updated_at")),
        "completed_at": str(_field(task, "completed_at")),
    }


def local_media_archive_stage(outcome: Mapping[str, Any]) -> tuple[str, str]:
    kind = outcome["file_outcome"]
    archived, skipped = outcome["archived_video_count"], outcome["skipped_video_count"]
    if kind == "preview_only":
        return "skipped", "仅预览，未移动文件"
    if kind == "conflict_skipped":
        return "skipped", f"冲突跳过 {skipped} 项，未新增归档"
    if kind not in {"archived", "already_in_place", "partial"} or outcome["unknown_video_count"]:
        return "manual_review", "归档结果待核对"
    already_in_place = outcome.get("already_in_place_video_count", 0)
    details = [f"已归档 {archived} 项"] if archived or not already_in_place else []
    if already_in_place:
        details.append(f"{already_in_place} 项已归位，无需移动")
    if skipped:
        details.append(f"冲突跳过 {skipped} 项")
    return "completed", " · ".join(details)


def local_media_video_summary(outcome: Mapping[str, Any]) -> str:
    """单任务和整批 Agent 回执使用同一组视频计数。"""
    archived, skipped = outcome["archived_video_count"], outcome["skipped_video_count"]
    already_in_place = outcome["already_in_place_video_count"]
    details = [f"归档 {archived} 个视频"]
    if already_in_place:
        details.append(f"已归位 {already_in_place} 个视频，无需移动")
    if skipped or not already_in_place:
        details.append(f"冲突跳过 {skipped} 个视频")
    return "，".join(details)


def _persisted_warnings(task: Any) -> tuple[str, ...]:
    return tuple(str(_field(task, "warning") or "").split("；"))


def local_media_warning_count(task: Any, result: Any = None) -> int:
    """仅统计需要查看的警告。策略说明仍保留在任务记录里。"""
    warnings = _field(result, "warnings", ()) or _persisted_warnings(task)
    return sum(
        bool(warning)
        and warning not in {LOCAL_PREVIEW_WARNING, LOCAL_REFRESH_NO_TARGET}
        and not re.fullmatch(rf"{LOCAL_CONFLICT_SKIP_PREFIX}\d+ 项", warning)
        for warning in (str(item).strip() for item in warnings)
    )


def local_media_qb_cleanup_warning(task: Any, result: Any = None) -> str:
    """任务重试和通知共用同一份收尾状态，区分请求失败和已受理待核对。"""
    for warning in (*_persisted_warnings(task), *(_field(result, "warnings", ()) or ())):
        if QB_REMOVAL_UNCONFIRMED in str(warning):
            return QB_REMOVAL_UNCONFIRMED
        if "qb任务移除失败" in "".join(str(warning).casefold().split()):
            return QB_CLEANUP_WARNING
    return QB_CLEANUP_WARNING if _field(result, "qb_cleanup_pending", False) else ""


def can_retry_qb_retirement(task: Any) -> bool:
    return (
        has_pending_qb_retirement(_field(task, "status"), _field(task, "warning"))
        and bool(_field(task, "qb_hash") and _field(task, "qb_identity"))
    )


def has_pending_qb_retirement(status: str, warning: object) -> bool:
    """归档终态仍可能需要保留清理凭据，包括缺少现代种子身份的旧记录。"""
    return status == "completed" and bool(local_media_qb_cleanup_warning({"warning": warning}))


def local_media_refresh_status(task: Any, result: Any = None, *, archive_status: str = "") -> str:
    """投影实际入队回执及任务警告，重建时不把无回执推定为完成。"""
    if archive_status == "skipped":
        return "skipped"
    status = str(_field(result, "media_refresh_status") or "").strip().lower()
    if status in LOCAL_REFRESH_LABELS:
        return status
    warnings = (*_persisted_warnings(task), *(_field(result, "warnings", ()) or ()))
    failure_markers = ("刷新失败", "刷新入队失败", "未刷新媒体库", "已跳过刷新")
    if any(any(marker in str(item) for marker in failure_markers) for item in warnings):
        return "failed"
    if any(str(item).strip() == LOCAL_REFRESH_NO_TARGET for item in warnings):
        return "skipped"
    return ""
