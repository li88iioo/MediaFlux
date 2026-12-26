"""整理删除审计：任何光鸭回收站调用都必须先持久化意图。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaLoginRequired, GuangYaWriteRejected, file_info_or_none
from app.logger import redact_sensitive_text
from app.modules.directory_scrape_errors import OrganizeWriteOutcomeUnknown


@dataclass(frozen=True)
class DeleteCandidate:
    file_id: str
    name: str
    parent_id: str
    size: int = 0
    gcid: str = ""


def _audit_fields(candidate: DeleteCandidate,
                  replacement: DeleteCandidate | None = None) -> dict:
    replacement = replacement or DeleteCandidate("", "", "", 0, "")
    return {
        "file_id": candidate.file_id,
        "file_name": candidate.name,
        "parent_id": candidate.parent_id,
        "size": candidate.size,
        "gcid": candidate.gcid,
        "replacement_file_id": replacement.file_id,
        "replacement_name": replacement.name,
        "replacement_size": replacement.size,
        "replacement_gcid": replacement.gcid,
    }


def record_blocked_delete(*, trigger: str, reason: str,
                          candidate: DeleteCandidate,
                          replacement: DeleteCandidate | None = None,
                          organize_log_id: int | None = None) -> int:
    safe_reason = redact_sensitive_text(reason or "")[:500]
    return db.add_organize_delete_audit(
        trigger=trigger, reason=safe_reason, status="blocked",
        organize_log_id=organize_log_id,
        provider_result="未调用光鸭 provider；对象保留",
        **_audit_fields(candidate, replacement),
    )


def read_recycle_outcome(
    client, candidate: DeleteCandidate, generation: int | None, *, confirmed: bool = False,
) -> Literal["recycled", "restored", "unknown"]:
    """按原凭据读回回收结果，只有已确认回收的原对象可认定为恢复。"""
    try:
        if _credential_generation(client) != generation:
            return "unknown"
        if not confirmed:
            matches = [item for item in client.list_recycle() if item.file_id == candidate.file_id]
            if len(matches) != 1:
                return "unknown"
            item = matches[0]
            if (
                item.name != candidate.name
                or (item.size and candidate.size and item.size != candidate.size)
                or (item.etag and candidate.gcid and item.etag != candidate.gcid)
            ):
                return "unknown"
        live = file_info_or_none(client.file_info, candidate.file_id)
        if live is None:
            outcome = "recycled"
        elif (
            confirmed and generation is not None and candidate.file_id and candidate.name and candidate.parent_id
            and candidate.size > 0 and candidate.gcid and not live.is_dir
            and (live.file_id, live.name, live.parent_id, live.size, live.etag)
            == (candidate.file_id, candidate.name, candidate.parent_id, candidate.size, candidate.gcid)
            and all(item.file_id and item.file_id != candidate.file_id for item in client.list_recycle())
            and file_info_or_none(client.file_info, candidate.file_id) == live
        ):
            outcome = "restored"
        else:
            return "unknown"
        return outcome if _credential_generation(client) == generation else "unknown"
    except Exception:
        return "unknown"


def _credential_generation(client) -> int | None:
    generation = getattr(client, "credential_generation", None)
    return generation if type(generation) is int else None


def execute_recycle_bin_delete(client, *, trigger: str, reason: str,
                               candidate: DeleteCandidate,
                               replacement: DeleteCandidate | None = None,
                               organize_log_id: int | None = None,
                               safe_failure_message: str = "",
                               delete_operation: Callable[[], object] | None = None,
                               on_intent: Callable[[int, int | None], None] | None = None) -> dict:
    audit_id = db.add_organize_delete_audit(
        trigger=trigger, reason=reason, status="pending",
        organize_log_id=organize_log_id,
        provider_result="等待光鸭回收站响应",
        **_audit_fields(candidate, replacement),
    )
    generation = _credential_generation(client)
    provider_result = "光鸭 provider 已接收，文件已移入回收站"
    if on_intent is not None:
        try:
            on_intent(audit_id, generation)
        except Exception as exc:
            error = "回收操作意图未能绑定到原日志，未调用光鸭回收站"
            db.update_organize_delete_audit(audit_id, status="blocked", error=error, provider_result=error)
            failure = RuntimeError(error)
            setattr(failure, "provider_write_not_started", True)
            raise failure from exc
    provider_error: Exception | None = None
    audit_status = "success"
    audit_error = ""
    outcome_unknown = False
    provider_not_called = False
    try:
        if delete_operation is None:
            client.delete([candidate.file_id])
        else:
            delete_operation()
    except Exception as exc:
        provider_not_called = (
            isinstance(exc, GuangYaLoginRequired)
            or bool(getattr(exc, "provider_write_not_started", False))
        )
        # 空目录客户端用 RuntimeError 补充操作说明，仅认其直接、同操作的明确拒绝。
        cause = exc.__cause__
        rejected = isinstance(exc, GuangYaWriteRejected) or (
            type(exc) is RuntimeError and isinstance(cause, GuangYaWriteRejected)
            and cause.operation == "delete_empty_directory"
        )
        outcome_unknown = not provider_not_called and not rejected
        if outcome_unknown and read_recycle_outcome(client, candidate, generation) == "recycled":
            outcome_unknown = False
            provider_result = "回收响应未确认，已按原文件 ID 核实移入光鸭回收站"
        else:
            provider_error = exc
            audit_status = "blocked" if provider_not_called else "interrupted" if outcome_unknown else "failed"
            if outcome_unknown:
                reason_text = "光鸭回收请求超时" if GuangYaClient._is_timeout_error(exc) else "光鸭回收响应未确认"
                audit_error = f"{reason_text}，结果待人工核对，请查看原文件及回收站，勿重复提交"
            else:
                audit_error = (safe_failure_message or "").strip()[:500] or redact_sensitive_text(
                    (exc.public_message or exc) if isinstance(exc, GuangYaWriteRejected) else exc
                )[:500]
            provider_result = (
                "未调用光鸭 provider；对象保留" if provider_not_called
                else audit_error if outcome_unknown else f"光鸭回收站调用失败：{audit_error}"[:500]
            )
    try:
        if not db.update_organize_delete_audit(
            audit_id, status=audit_status, error=audit_error, provider_result=provider_result,
        ):
            raise RuntimeError("删除审计记录更新失败")
    except Exception as exc:
        if audit_status == "success" or outcome_unknown:
            raise OrganizeWriteOutcomeUnknown(
                audit_error or "光鸭已确认回收，本地删除审计记录更新失败，请核对，勿重复提交"
            ) from exc
        raise
    if provider_error is not None:
        if provider_not_called:
            raise provider_error
        if outcome_unknown:
            raise OrganizeWriteOutcomeUnknown(audit_error) from provider_error
        raise RuntimeError(audit_error) from provider_error
    return {"audit_id": audit_id, "status": "success"}
