"""整理日志纠偏服务。

所有写操作都要求完整媒体组快照、操作令牌和版本校验，并由
OrganizeTaskManager 的统一写锁异步执行。历史或损坏快照只读展示。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Callable

from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import organize_history as organize_history_repo
from app.clients.guangya import (
    GuangYaClient,
    GuangYaFile,
    GuangYaReadRejected,
    file_info_or_none,
    close_guangya_client,
)
from app.logger import get_logger
from app.modules.guangya_compensation import restore_guangya_file
from app.modules.directory_scrape_errors import (
    DirectoryScrapeConflictError,
    DirectoryScrapeStateError,
    OrganizeWriteOutcomeUnknown,
)
from app.modules.media_identity import confirmed_manual_position
from app.repositories.organize_history import begin_return_compensation
from app.modules.nsfw import (
    CleanTitleCandidate,
    build_clean_title_candidate,
    normalize_code,
)
from app.modules.organize import (
    OrganizePlan,
    Organizer,
    OrganizeRules,
    organize_rules_snapshot,
    organize_rules_snapshot_changes,
    restore_organize_rules_snapshot,
)
from app.modules.organize_delete_audit import (
    DeleteCandidate,
    execute_recycle_bin_delete,
    read_recycle_outcome,
    record_blocked_delete,
)
from app.modules.organize_identity import (
    _confirmation_tmdb_scope, _usable_filename_identity_hint, mixed_confirmation_season_years,
)
from app.modules.organize_postprocess import (
    companion_target_name,
    normalize_media_number,
)
from app.modules.organize_results import organize_handoff_downstream, organize_strm_error
from app.modules.recognition.cleaner import _comparison_key
from app.modules.scraper import (
    Candidate,
    MatchResult,
    TMDBScraper,
    extract_recognition_context,
    resolve_chapter_position,
)
from app.modules.strm import cleanup_deleted_cloud_files, configured_strm_source_plans, safe_path_component
from app.sensitive_data import redact_sensitive_text

if TYPE_CHECKING:
    from app.modules.directory_scrape import FixedMatchScraper, PreviewSnapshotGuangYaClient

logger = get_logger(__name__)


def correction_preview_digest(preview: dict) -> str:
    return hashlib.sha256(json.dumps(
        preview, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


BUSY_STATUSES = {"reorganizing", "returning", "reverting", "deleting"}
REORGANIZE_STATUSES = {"success", "failed", "skipped", "manual", "reverted", "interrupted"}
RETURN_STATUSES = {"success", "failed", "reverted", "interrupted"}
REVERT_STATUSES = {"success"}
DELETE_STATUSES = {"success", "failed", "skipped", "reverted", "interrupted"}
MANUAL_DELETE_STATUSES = DELETE_STATUSES | {"partial_failed"}
_DUPLICATE_DELETE_REASON = "同版本保留已归档版本，自动回收来源新文件"


@dataclass
class CorrectionItem:
    id: int
    file_id: str
    role: str
    original_parent_id: str
    original_name: str
    current_parent_id: str
    current_name: str
    size: int = 0
    etag: str = ""


@dataclass
class AppliedTransition:
    item: CorrectionItem
    before_parent_id: str
    before_name: str
    after_parent_id: str
    after_name: str
    step_id: int


class OrganizeCorrectionService:
    def __init__(self, client: GuangYaClient | PreviewSnapshotGuangYaClient | None = None,
                 scraper: TMDBScraper | FixedMatchScraper | None = None):
        from app.modules.directory_scrape import FixedMatchScraper

        self._owns_client = client is None
        self._owns_scraper = scraper is None
        self.client = client if client is not None else GuangYaClient()
        self.scraper = scraper.delegate if isinstance(scraper, FixedMatchScraper) else (
            scraper if scraper is not None else TMDBScraper()
        )
        self.organizer = Organizer(client=self.client, scraper=scraper if scraper is not None else self.scraper)
        self._closed = False

    def close(self) -> None:
        """释放纠偏服务内部创建的客户端，保留注入依赖所有权。"""
        if self._closed:
            return
        self._closed = True
        self.organizer.close()
        if self._owns_scraper:
            close = getattr(self.scraper, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    logger.warning(
                        "关闭整理纠偏 TMDB Scraper 失败 type=%s",
                        type(exc).__name__,
                    )
        if self._owns_client:
            close_guangya_client(self.client)

    @staticmethod
    def _row_dict(row) -> dict:
        return {key: row[key] for key in row.keys()}

    @staticmethod
    def _decode_release_parse(raw: object) -> dict | None:
        if not raw:
            return None
        if isinstance(raw, dict):
            return dict(raw)
        try:
            payload = json.loads(str(raw))
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _snapshot_complete(data: dict, items: list[dict]) -> tuple[bool, str]:
        if data.get("legacy_incomplete"):
            return False, "历史日志缺少原文件名或父目录快照，仅允许查看，禁止猜测式回退。"
        if not items:
            return False, "日志没有媒体组成员快照，仅允许查看。"
        videos = [item for item in items if item.get("role") == "video"]
        if len(videos) != 1:
            return False, "媒体组必须且只能包含一个主视频快照，当前记录禁止写操作。"
        for item in items:
            if not all(str(item.get(field) or "").strip() for field in (
                "file_id", "original_parent_id", "original_name",
                "current_parent_id", "current_name",
            )):
                return False, "媒体组存在不完整成员快照，当前记录禁止写操作。"
        return True, ""

    def _rules_for_log(self, data: dict) -> OrganizeRules:
        """已落库的成人身份不随来源失效而退回 TMDB；未识别日志仍按来源判断。"""
        rules = OrganizeRules.from_config()
        if str(data.get("provider") or "").strip().lower() in {"metatube", "clean_title"}:
            # 仅约束这条历史日志的人工纠偏，不改变全局自动扫描开关。
            return replace(rules, nsfw_enabled=True, nsfw_exclusive=True)
        return rules.for_source(str(data.get("source_dir_id") or ""), client=self.client)

    def detail(self, log_id: int, *, confirmation_id: str = "") -> dict:
        row = db.get_organize_log(log_id)
        if not row:
            raise LookupError("日志不存在")
        data = self._row_dict(row)
        data["release_parse"] = self._decode_release_parse(
            data.pop("release_parse_json", "")
        )
        items = [self._row_dict(item) for item in db.list_organize_log_items(log_id)]
        steps = [self._row_dict(step) for step in organize_history_repo.list_organize_operation_steps(log_id)]
        complete, safety_notice = self._snapshot_complete(data, items)
        status = str(data.get("status") or "")
        pending_recycles = (
            organize_history_repo.pending_organize_recycle_verifications(log_id=log_id, limit=1)
            if status in {"deleting", "partial_failed", "interrupted", "deleted"} else []
        )
        delete_pending = bool(pending_recycles)
        partial_delete = status == "partial_failed" and data.get("operation_type") == "delete" and any(
            item["status"] == "deleted" for item in items
        )
        if confirmation_id:
            self._reorganize_confirmation(log_id, status, expected=confirmation_id)
        busy = status in BUSY_STATUSES
        data["items"] = items
        data["related_logs"] = [dict(row) for row in organize_history_repo.list_related_organize_logs(log_id)]
        data["operations"] = steps
        data["delete_audits"] = [
            self._row_dict(audit)
            for audit in db.list_organize_delete_audits(log_id, limit=300)
        ]
        data["delete_verification_pending"] = delete_pending
        has_reversible_step = any(
            step.get("status") == "success" and step.get("action") == "move_rename"
            for step in steps
        ) or (complete and status in REVERT_STATUSES and bool(organize_history_repo.list_latest_reversible_organize_steps(log_id)))
        data["allowed_actions"] = {
            "search": complete,
            "preview": complete and not busy,
            "reorganize": complete and not delete_pending and status in REORGANIZE_STATUSES,
            "return_to_source": complete and not delete_pending and status in RETURN_STATUSES,
            "revert": complete and has_reversible_step and status in REVERT_STATUSES,
            "delete": complete and (delete_pending or status in DELETE_STATUSES or partial_delete),
            # 待确认日志可按所属确认组跳过（与 Telegram 每组的终止按钮一致），文件保持原位。
            "skip": status == "manual" and bool(
                confirmation_id or organize_confirmations_repo.pending_confirmation_tokens_by_log([log_id])
            ),
        }
        if not complete:
            data["safety_notice"] = safety_notice
        elif delete_pending:
            data["safety_notice"] = (
                "云端已确认回收，STRM 或媒体库刷新待收尾。再次打开本条回收操作只会补本地收尾。"
                if pending_recycles[0]["step_status"] == "success"
                else "回收结果待核验。再次打开本条回收操作只会核对原文件和回收站。"
            )
        elif partial_delete:
            data["safety_notice"] = "媒体组已部分回收。再次输入 DELETE 后只会核验并处理剩余成员。"
        elif status == "interrupted":
            data["safety_notice"] = "检测到上次进程中断；执行前会重新核验全部云端快照，不会自动续写。"
        elif status in {"partial_failed", "revert_failed"}:
            data["safety_notice"] = (
                "检测到云端操作或补偿未完整完成。系统已冻结自动写操作；"
                "请根据成员快照和操作步骤人工核对云端现状，禁止猜测式续写。"
            )
        rules = self._rules_for_log(data)
        nsfw_only = rules.nsfw_exclusive
        data["recognition"] = {
            "provider": "metatube" if nsfw_only else "tmdb",
            "label": "MetaTube / 清洗标题" if nsfw_only else "TMDB",
            "nsfw_only": nsfw_only,
            "query_placeholder": (
                "输入番号或包含番号的文件名" if nsfw_only else "输入片名或剧名"
            ),
        }
        return data

    @staticmethod
    def _reorganize_confirmation(
        log_id: int, status: str, *, expected: str | None = None, missing_season: bool = False, conn=None,
    ) -> tuple[str, int | None]:
        owner = (organize_confirmations_repo.correction_log_confirmation(log_id, expected_token=expected or "", conn=conn)
                 if status == "manual" else None)
        if owner is not None and (
            not owner["latest_log"] or owner["status"] in {"queued", "running", "cancelled"}
        ):
            raise DirectoryScrapeConflictError("原待确认组或关联日志已变化，请刷新后重新选择")
        token = (owner["token"] if owner is not None
                 and owner["status"] == "pending" and owner["expires_at"] > db.now() else "")
        if expected is not None and token != expected:
            raise DirectoryScrapeConflictError("原待确认组已变化，请刷新后重新选择")
        if missing_season and token and owner is not None and owner["manual_season_correction"]:
            raise DirectoryScrapeConflictError("这组文件仍缺少可用季号，请填写季号后重新预览")
        return token, owner["manual_candidate_index"] if token and owner is not None else None

    @staticmethod
    def _validate_confirmation_log_selection(entries: list[dict]) -> None:
        groups: dict[str, list[int]] = {}
        for entry in entries:
            if token := entry.get("confirmation_id"):
                groups.setdefault(token, []).append(int(entry["log_id"]))
        if not groups:
            return
        current = organize_confirmations_repo.query_organize_confirmations(
            tokens=list(groups), page_size=len(groups), include_correction_logs=True,
        )["log_ids"]
        if current != {token: sorted(log_ids) for token, log_ids in groups.items()}:
            raise DirectoryScrapeConflictError("原待确认组或关联日志已变化，请刷新并选择完整媒体组")

    def validate_batch(self, log_ids: list[int], action: str) -> list[dict]:
        """批量操作写入前统一校验；任何不合格成员都会阻止整个批次。"""
        unique_ids = list(dict.fromkeys(log_id for log_id in log_ids))
        if len(unique_ids) != len(log_ids):
            raise ValueError("批量日志列表包含重复 ID")
        if action == "delete" and not unique_ids:
            raise ValueError("请至少选择一条整理日志")
        if action != "delete" and len(unique_ids) < 2:
            raise ValueError("批量操作至少选择两条整理日志")
        if len(unique_ids) > 50:
            raise ValueError("单次批量操作最多支持 50 条整理日志")
        action_key = {
            "reorganize": "reorganize",
            "revert": "revert",
            "delete": "delete",
        }.get(action)
        if not action_key:
            raise ValueError("不支持的批量操作")
        details = [self.detail(log_id) for log_id in unique_ids]
        if action == "delete" and any(item["delete_verification_pending"] for item in details):
            raise ValueError("选中日志有原回收待核验或待收尾，请打开对应日志单独处理")
        movies = [str(item["id"]) for item in details if item.get("media_type") != "tv"]
        if movies and action == "revert":
            raise ValueError(
                "批量操作仅支持剧集，选择中包含电影或未知类型日志: "
                + ", ".join(f"#{item}" for item in movies)
            )
        blocked = [
            str(item["id"]) for item in details
            if not item.get("allowed_actions", {}).get(action_key)
        ]
        if blocked:
            raise ValueError(
                "以下日志当前不允许执行该批量操作: "
                + ", ".join(f"#{item}" for item in blocked)
            )
        return details

    @staticmethod
    def _batch_candidate(candidate: dict | None) -> dict:
        if not isinstance(candidate, dict):
            raise ValueError("请先选择正确作品并预览整批纠正结果")
        if "episode" in candidate:
            raise ValueError("批量纠正必须保留每条记录的集号，不能统一覆盖集号")
        tmdb_id = str(candidate.get("tmdb_id") or "").strip()
        provider = str(candidate.get("provider") or "tmdb").strip().lower()
        external_id = str(candidate.get("external_id") or tmdb_id).strip()
        media_type = str(candidate.get("media_type") or "").strip()
        if (provider not in {"tmdb", "metatube", "clean_title"}
                or not external_id or media_type not in {"tv", "movie"}):
            raise ValueError("请选择有效的媒体候选")
        if provider == "tmdb":
            if not external_id.isdigit() or int(external_id) <= 0 or (tmdb_id and tmdb_id != external_id):
                raise ValueError("TMDB ID 无效或候选身份不一致")
            tmdb_id = external_id
        season = candidate.get("season")
        if season is not None and (type(season) is not int or not 0 <= season <= 999):
            raise ValueError("季号必须为 0–999 的整数")
        return {
            "tmdb_id": tmdb_id, "media_type": media_type,
            "title": str(candidate.get("title") or "").strip(),
            "year": str(candidate.get("year") or "").strip(),
            "provider": provider, "external_id": external_id, "season": season,
        }

    def preview_batch(self, entries: list[dict], candidate: dict | None) -> dict:
        """对明确候选统一做无写入预检；保留各文件位置，不采用旧身份。"""
        selected = self._batch_candidate(candidate)
        ids = [entry["log_id"] for entry in entries]
        if len(ids) != len(set(ids)) or not 2 <= len(ids) <= 50:
            raise ValueError("请选择 2–50 条不同的整理日志")
        self._validate_confirmation_log_selection(entries)
        original_group = entries[0].get("confirmation_id")
        bound_series = (
            selected["media_type"] == "tv" and original_group
            and all(entry.get("confirmation_id") == original_group for entry in entries)
        )
        items: list[dict] = []
        title_groups: dict[str, list[int]] = {}
        series_sources: list[tuple[tuple[str, str, str], tuple[int, str]]] = []
        destinations: dict[tuple[str, str, str], int] = {}
        source_files: dict[str, int] = {}
        directory_cache: dict[str, list[GuangYaFile]] = {}
        errors: dict[int, str] = {}
        for entry in entries:
            log_id = int(entry["log_id"])
            row = {"log_id": log_id, "original_name": ""}
            try:
                confirmation_id = entry.get("confirmation_id", "")
                detail = self.detail(log_id, confirmation_id=confirmation_id) if confirmation_id else self.detail(log_id)
                row["original_name"] = detail.get("original_name") or detail.get("current_name") or ""
                if detail["version"] != entry["expected_version"]:
                    raise ValueError("日志状态或版本已变化，请刷新后重新预览")
                if not detail.get("allowed_actions", {}).get("reorganize"):
                    raise ValueError(detail.get("safety_notice") or "当前日志不允许纠正识别")
                members = self._load_items(log_id)
                video = self._video(members)
                row["original_name"] = video.original_name
                original_path = str(detail.get("original_path") or "")
                context = extract_recognition_context(video.original_name, original_path)
                # 只用原始标题分组，不用可能识别错的旧 title/TMDB ID。
                title = _usable_filename_identity_hint(video.original_name) or context.folder_title
                key = _comparison_key(title).replace(" ", "")
                year = context.filename_year or context.folder_year
                if key:
                    title_groups.setdefault(key + ":" + year, []).append(log_id)
                    if bound_series and year and context.media_type == "tv" and context.season is not None:
                        marker, conflict = _confirmation_tmdb_scope(video.original_name, original_path)
                        if not conflict and video.original_parent_id:
                            series_sources.append(((key, video.original_parent_id, marker), (context.season, year)))
                else:
                    # 裸集号没有标题时，仅在同一原始目录中允许人工指定同一作品。
                    title_groups.setdefault("directory:" + video.original_parent_id, []).append(log_id)
                self._verify_items(members)
                preview = self.preview_reorganize(log_id, **selected, confirmation_id=confirmation_id)
                if not preview["target_root_id"]:
                    raise ValueError("尚未配置归档目标目录")
                target_dir = self.organizer._find_existing_dir_chain(
                    preview["target_root_id"], preview["target_path"], directory_cache,
                )
                if target_dir is not None:
                    self._verify_targets_available([
                        (member, target_dir, planned["to_name"])
                        for member, planned in zip(members, preview["items"])
                    ])
                for member in preview["items"]:
                    file_id = str(member["file_id"])
                    target = (str(preview["target_root_id"]), preview["target_path"].casefold(), member["to_name"].casefold())
                    other = source_files.get(file_id) or destinations.get(target)
                    if other is not None:
                        message = f"与日志 #{other} 指向同一文件或同一目标，请分开处理"
                        errors[log_id] = message
                        errors[other] = f"与日志 #{log_id} 指向同一文件或同一目标，请分开处理"
                    source_files[file_id] = log_id
                    destinations[target] = log_id
                row.update(preview)
            except Exception as exc:
                errors[log_id] = str(exc)
            items.append(row)
        # 同一个已冻结剧集组可以跨年，但同一来源季出现两个年份仍有翻拍歧义。
        same_series = (
            len(series_sources) == len(entries)
            and len({identity for identity, _ in series_sources}) == 1
            and not mixed_confirmation_season_years(position for _, position in series_sources)
        )
        if len(title_groups) > 1 and not same_series:
            for log_ids in title_groups.values():
                for log_id in log_ids:
                    errors.setdefault(log_id, "选中了不同作品或无法证明同一作品的文件，请按原始标题分组纠正")
        for row in items:
            if row["log_id"] in errors:
                row["error"] = errors[row["log_id"]]
        digest = correction_preview_digest(
            {"entries": entries, "candidate": selected, "items": items},
        ) if not errors else ""
        return {"items": items, "errors": [{"log_id": key, "error": value} for key, value in errors.items()],
                "can_execute": not errors, "preview_digest": digest}

    def run_batch(self, action: str, entries: list[dict], confirm_text: str = "", *,
                  candidate: dict | None = None, preview_digest: str = "") -> dict:
        """纠正识别先复核整批预览；复用单条写链路，保留逐条失败回执。"""
        previews: dict[int, dict] = {}
        if action == "reorganize":
            batch = self.preview_batch(entries, candidate)
            if not batch["can_execute"] or not preview_digest or batch["preview_digest"] != preview_digest:
                raise ValueError("批量预览已失效或存在错误，请重新预览并确认")
            previews = {item["log_id"]: item for item in batch["items"]}
        else:
            self.validate_batch([entry["log_id"] for entry in entries], action)
        completed: list[dict] = []
        failed: list[dict] = []
        warnings: list[str] = []
        download_finalizers: dict[str, Callable[[], list[str]]] = {}

        prepared_deletes: dict[int, list[CorrectionItem]] = {}
        cleanup_directories: list[GuangYaFile] = []
        cleanup_protected: set[str] = set()
        staging_requests: dict[str, list[dict]] = {}
        deleted_in_batch: set[str] = set()
        if action == "delete":
            if confirm_text != "DELETE":
                raise ValueError("请输入 DELETE 确认批量移入光鸭回收站")
            for entry in entries:
                log_id = int(entry["log_id"])
                try:
                    prepared_deletes[log_id] = self._prepare_delete_group(
                        log_id, str(entry["operation_token"]), confirm_text,
                    )
                except Exception as exc:
                    logger.error("批量删除预检失败 log=%s type=%s", log_id, type(exc).__name__)
                    return {
                        "success": False, "action": action, "requested": len(entries),
                        "completed": [], "failed": [{"log_id": log_id, "error": str(exc)}],
                        "warnings": [], "deleted": 0, "empty_dirs_cleaned": 0,
                    }
            cleanup_directories, cleanup_protected, staging_requests, warnings = self._capture_delete_cleanup(
                {item.current_parent_id for items in prepared_deletes.values() for item in items},
                OrganizeRules.from_config(),
            )
            if not db.claim_organize_log_operations_batch(
                entries, "deleting", tuple(MANUAL_DELETE_STATUSES)
            ):
                return {
                    "success": False, "action": action, "requested": len(entries),
                    "completed": [],
                    "failed": [{"log_id": int(entry["log_id"]),
                                "error": "日志状态或版本已变化，请刷新后重试"}
                               for entry in entries],
                    "warnings": [], "deleted": 0, "empty_dirs_cleaned": 0,
                }

        for entry in entries:
            log_id = int(entry["log_id"])
            token = str(entry["operation_token"])
            version = int(entry["expected_version"])
            try:
                if action == "reorganize":
                    result = self._execute_reorganize(
                        log_id, token, version, previews[log_id], deferred_download_finalizers=download_finalizers,
                    )
                elif action == "revert":
                    result = self.revert_latest(log_id, token, version)
                else:
                    result = self._execute_claimed_delete(
                        log_id, token, prepared_deletes[log_id], deleted_in_batch=deleted_in_batch,
                    )
                completed.append({"log_id": log_id, "result": result})
                warnings.extend(result.get("warnings") or [])
            except Exception as exc:
                logger.error("批量操作失败 action=%s log=%s type=%s", action, log_id, type(exc).__name__)
                failed.append({"log_id": log_id, "error": str(exc)})
        for finalize in download_finalizers.values():
            warnings.extend(finalize())
        empty_dirs_cleaned = 0
        if action == "delete" and completed:
            owners = {
                item.current_parent_id: row["log_id"]
                for row in completed for item in prepared_deletes[row["log_id"]]
            }
            empty_dirs_cleaned, directory_warnings = self._finish_delete_cleanup(
                log_id=completed[0]["log_id"],
                directories=cleanup_directories,
                protected=cleanup_protected, directory_log_ids=owners,
                staging_requests=staging_requests,
                failed_parents={item.current_parent_id for row in failed
                                for item in prepared_deletes[row["log_id"]]},
            )
            warnings.extend(directory_warnings)
        return {
            "success": not failed,
            "action": action,
            "requested": len(entries),
            "completed": completed,
            "failed": failed,
            "deleted": len(deleted_in_batch),
            "empty_dirs_cleaned": empty_dirs_cleaned,
            "warnings": warnings,
        }

    def search_candidates(self, log_id: int, query: str = "", year: str = "",
                          media_type: str = "", *, confirmation_id: str = "") -> list[dict | CleanTitleCandidate]:
        detail = self.detail(log_id, confirmation_id=confirmation_id) if confirmation_id else self.detail(log_id)
        if not detail["allowed_actions"]["search"]:
            raise ValueError(detail.get("safety_notice") or "该日志不能人工纠偏")
        query = (query or detail.get("title") or detail.get("original_name") or "").strip()
        rules = self._rules_for_log(detail)
        if rules.nsfw_exclusive:
            with self.organizer._nsfw_recognizer_lease(rules) as recognizer:
                if recognizer is None:
                    raise ValueError("成人来源未配置可用的 MetaTube 服务")
                candidates = recognizer.candidates(query)
            if candidates:
                return [self._candidate_dict(item) for item in candidates]
            seed = (
                query or detail.get("original_name") or detail.get("current_name") or ""
            )
            fallback = build_clean_title_candidate(
                str(seed), rules.nsfw_strip_domains,
            )
            return [fallback] if fallback is not None else []
        media_type = "tv" if media_type == "tv" else (
            "movie" if media_type == "movie" else detail.get("media_type") or "movie"
        )
        candidates = self.scraper.search_candidates(query, year, media_type)
        return [self._candidate_dict(item) for item in candidates]

    @staticmethod
    def _candidate_dict(item: Candidate) -> dict:
        provider = str(getattr(item, "provider", "") or "tmdb").strip().lower()
        external_id = str(getattr(item, "external_id", "") or item.tmdb_id or "").strip()
        return {
            "tmdb_id": item.tmdb_id,
            "title": item.title,
            "year": item.year,
            "score": item.score,
            "media_type": item.media_type,
            "provider": provider,
            "external_id": external_id,
        }

    @staticmethod
    def _to_item(row) -> CorrectionItem:
        return CorrectionItem(
            id=int(row["id"]), file_id=str(row["file_id"] or ""),
            role=str(row["role"] or "metadata"),
            original_parent_id=str(row["original_parent_id"] or ""),
            original_name=str(row["original_name"] or ""),
            current_parent_id=str(row["current_parent_id"] or ""),
            current_name=str(row["current_name"] or ""),
            size=int(row["size"] or 0), etag=str(row["etag"] or ""),
        )

    def _load_items(self, log_id: int) -> list[CorrectionItem]:
        return [self._to_item(row) for row in db.list_organize_log_items(log_id)]

    @staticmethod
    def _video(items: list[CorrectionItem]) -> CorrectionItem:
        videos = [item for item in items if item.role == "video"]
        if len(videos) != 1:
            raise ValueError("日志必须且只能包含一个主视频快照")
        return videos[0]

    def _match(self, tmdb_id: str, media_type: str, *, provider: str, external_id: str,
               rules: OrganizeRules, source_values: tuple[str, ...]) -> MatchResult:
        """按来源边界解析人工候选；成人来源绝不接受 TMDB 回退。"""
        normalized_provider = (provider or "").strip().lower()
        if rules.nsfw_exclusive:
            if normalized_provider not in {"metatube", "clean_title"} or not (external_id or "").strip():
                raise ValueError("请选择有效的成人内容候选")
            if normalized_provider == "clean_title":
                source_seed = next((value for value in source_values if (value or "").strip()), "")
                fallback = build_clean_title_candidate(
                    source_seed, rules.nsfw_strip_domains,
                )
                if fallback is None:
                    raise ValueError("原文件名无法生成安全的清洗标题")
                resolved_code = normalize_code(fallback.get("external_id") or "")
                if normalize_code(external_id) != resolved_code:
                    raise ValueError("清洗标题候选番号与原文件不一致，请重新生成")
                # Web 请求中的 title 可被修改；清洗入库始终以原文件服务端重算结果为准。
                resolved_title = (fallback.get("title") or resolved_code).strip()
                metadata = {
                    **dict(fallback.get("metadata") or {}),
                    "number": resolved_code,
                    "title": resolved_title,
                    "fallback": True,
                }
                return MatchResult(
                    title=resolved_title, media_type="movie", confidence=1.0,
                    provider="clean_title", external_id=resolved_code,
                    metadata=metadata, status="matched", locked=True,
                )
            with self.organizer._nsfw_recognizer_lease(rules) as recognizer:
                if recognizer is None:
                    raise ValueError("成人来源未配置可用的 MetaTube 服务")
                # 人工纠偏允许改正原来的错误番号，身份来自所选条目的真实详情。
                result, _ = recognizer.resolve(external_id.strip())
            return result
        if normalized_provider not in {"", "tmdb"}:
            raise ValueError("普通媒体来源只允许使用 TMDB 候选")
        resolved_tmdb_id = (tmdb_id or external_id or "").strip()
        result = self.scraper.match_from_tmdb(resolved_tmdb_id, media_type)
        if result.need_confirm or not result.tmdb_id:
            raise ValueError(result.error or "TMDB 详情不存在")
        return result

    def _verify_target_identity(self, match: MatchResult, target_path: str) -> None:
        if Organizer._match_provider(match) not in {"metatube", "clean_title"}:
            if not match.title.strip():
                raise ValueError("TMDB 详情缺少作品片名，请重新选择候选")
            return
        # 成人纠偏始终为 movie；target_path 即媒体根目录，身份只来自历史记录。
        plan = OrganizePlan(
            file_id="", original_name="", original_path="", match=match,
            media_root_path=target_path, identity_guard_required=True,
        )
        reason = self.organizer._identity_guard_reason(plan, {}, {})
        if reason:
            raise ValueError(reason)

    def preview_reorganize(
        self, log_id: int, tmdb_id: str, media_type: str,
        title: str = "", year: str = "",
        season: int | None = None, episode: int | None = None,
        *, provider: str = "", external_id: str = "", confirmation_id: str = "",
    ) -> dict:
        detail = self.detail(log_id, confirmation_id=confirmation_id) if confirmation_id else self.detail(log_id)
        owner, manual_candidate_index = self._reorganize_confirmation(
            log_id, detail["status"], expected=confirmation_id or None,
            missing_season=media_type == "tv" and season is None,
        )
        if not detail["allowed_actions"]["preview"]:
            raise ValueError(detail.get("safety_notice") or "当前状态不能重新整理")
        items = self._load_items(log_id)
        video = self._video(items)
        rules = self._rules_for_log(detail)
        source_name = video.original_name or video.current_name
        parent_path = str(detail.get("original_path") or "")
        match = self._match(
            tmdb_id, media_type,
            provider=provider, external_id=external_id, rules=rules,
            source_values=(video.original_name, video.current_name, parent_path),
        )
        parsed = self.organizer._parse_media_fields(source_name)
        if match.media_type == "movie" and not rules.nsfw_exclusive:
            from app.modules.naming import movie_part_position

            parsed["part"], ambiguous = movie_part_position(source_name, title=match.title, metadata=match.metadata)
            if ambiguous:
                raise ValueError("文件分片顺序无法确认，请先核对原名并明确 CD 编号")
        if rules.nsfw_exclusive:
            from app.modules.nsfw import extract_nsfw_multipart
            metadata = match.metadata or {}
            multipart = extract_nsfw_multipart(
                source_name, rules.nsfw_strip_domains, parent_path=parent_path,
                title=str(metadata.get("original_title") or metadata.get("title") or match.title or ""),
            )
            if multipart is not None and multipart.conflicting:
                raise ValueError(multipart.reason)
            if multipart is not None and multipart.part_index is not None:
                parsed["part"] = multipart.part_index
        try:
            release_parse = self.scraper.parse_media(source_name, parent_path, match)
            parsed_season = normalize_media_number(release_parse.effective_season)
            parsed_episode = normalize_media_number(release_parse.effective_episode)
        except (AttributeError, TypeError, ValueError):
            release_parse = None
        else:
            if parsed_season is not None:
                parsed["season"] = parsed_season
            if parsed_episode is not None:
                parsed["episode"] = parsed_episode
        if parsed.get("season") is None:
            parsed["season"] = normalize_media_number(detail.get("season"))
        if parsed.get("episode") is None:
            parsed["episode"] = normalize_media_number(detail.get("episode"))
        confirmed = confirmed_manual_position(detail.get("release_parse")) if match.media_type == "tv" else None
        if confirmed is not None:
            # 人工位置是独立于原始发布名的已确认事实；只有显式新覆盖才改变它。
            parsed["season"], parsed["episode"] = confirmed["season"], confirmed.get("episode")
        if match.media_type != "tv" and (season is not None or episode is not None):
            raise ValueError("电影不支持季号或集号覆盖")
        if season is not None:
            parsed["season"] = normalize_media_number(season)
        if episode is not None:
            parsed["episode"] = normalize_media_number(episode)
        if match.media_type == "tv":
            parsed_episode = normalize_media_number(parsed.get("episode"))
            if parsed_episode is None:
                raise ValueError("无法确定该文件集号，请在单条详情中补填集号后重新预览")
            tmdb_detail = (
                self.scraper.get_detail(match.tmdb_id, match.media_type)
                if Organizer._match_provider(match) == "tmdb" and isinstance(self.scraper, TMDBScraper)
                else None
            )
            if (tmdb_detail is not None and season is None and confirmed is None and release_parse is not None
                    and release_parse.source_season is None and release_parse.effective_season is None):
                # 裸集的历史日志可能已假定 S01。沿统一解析重新核实篇章，再使用原记录的季号。
                chapter, unresolved = resolve_chapter_position(
                    release_parse.context, match, tmdb_detail, episode=parsed_episode,
                    source_episode=release_parse.source_episode, source_season=release_parse.source_season,
                    tmdb_identity=True,
                )
                if unresolved:
                    raise DirectoryScrapeConflictError(f"{unresolved}。请填写季号后重新预览")
                if chapter is not None:
                    parsed["season"], parsed["episode"] = chapter.target_season, chapter.target_episode
            if parsed.get("season") is None:
                parsed["season"] = 1
            if tmdb_detail is not None:
                validation = self.scraper.validate_position(
                    tmdb_detail, match.media_type, parsed.get("season"), parsed.get("episode")
                )
                if validation.get("required") and not validation.get("passed"):
                    raise ValueError(self.scraper.position_validation_error(validation))
        parsed["type"] = match.media_type
        current_file = GuangYaFile(
            video.file_id, video.current_name or video.original_name, False,
            video.size, video.etag, video.current_parent_id,
        )
        new_name = self.organizer.build_new_name(match, current_file, parsed, rules)
        main, region, resolved_year = self.organizer.classify(match, rules)
        parts = [main]
        if rules.region_split and Organizer._match_provider(match) not in {"metatube", "clean_title"}:
            parts.append(region)
        if rules.year_split and resolved_year:
            parts.append(resolved_year)
        parts.extend(self.organizer.build_media_path_parts(match, parsed, rules))
        target_path = "/".join(parts)
        self._verify_target_identity(match, target_path)
        self._verify_items(items)
        planned = []
        for item in items:
            target_name = new_name if item.role == "video" else companion_target_name(
                video.current_name or video.original_name, new_name,
                item.current_name or item.original_name,
            )
            planned.append({
                "item_id": item.id, "file_id": item.file_id, "role": item.role,
                "from_parent_id": item.current_parent_id,
                "from_name": item.current_name,
                "to_name": target_name,
            })
        return {
            "log_id": log_id,
            "version": int(detail.get("version") or 1),
            "confirmation_id": owner,
            **({"_manual_candidate_index": manual_candidate_index} if owner else {}),
            **({"_season_selected": True} if owner and match.media_type == "tv" and season is not None else {}),
            "match": {
                "tmdb_id": match.tmdb_id, "title": match.title, "year": match.year,
                "media_type": match.media_type,
                "provider": Organizer._match_provider(match),
                "external_id": Organizer._match_external_id(match),
                "metadata": {"number": str(match.metadata.get("number") or "")},
            },
            "target_root_id": rules.target_dir_id,
            "target_path": target_path,
            "media_dir": self.organizer.build_media_dir(match, rules),
            "file_name": new_name,
            "season": parsed.get("season"),
            "episode": parsed.get("episode"),
            "manual_position": {
                "version": 1, "source": "manual_correction",
                "season": parsed.get("season"), "episode": parsed.get("episode"),
            } if match.media_type == "tv" and (confirmed is not None or season is not None or episode is not None) else None,
            "items": planned,
            "rules_snapshot": organize_rules_snapshot(rules),
            "cloud_write": False,
        }

    def submit_reorganize(self, preview: dict, operation_token: str, *, confirmation_actor: str,
                          confirmation_id: str = "") -> dict:
        """提交已冻结的单条纠偏预览；与 Web 共用执行、回滚、确认收尾及 STRM 联动。"""
        from copy import deepcopy
        from app.modules.organize_tasks import get_organize_manager

        if confirmation_actor not in {"human", "agent"}:
            raise ValueError("识别确认来源无效")
        frozen = deepcopy(preview)
        log_id, version = frozen["log_id"], frozen["version"]
        if confirmation_id:
            self._validate_confirmation_log_selection([{"log_id": log_id, "confirmation_id": confirmation_id}])
        owner = frozen.get("confirmation_id", "")
        current = self.detail(log_id, confirmation_id=owner) if owner else self.detail(log_id)
        if current["version"] != version or not current["allowed_actions"]["reorganize"]:
            raise ValueError("日志状态或版本已变化，请重新预览")
        if organize_history_repo.has_organize_recycle_operation(log_id, operation_token):
            raise DirectoryScrapeConflictError("原回收令牌已使用，请重新预览并确认新操作")
        if not owner:
            self._reorganize_confirmation(log_id, current["status"], expected="")
        if not self.client.logged_in:
            raise ValueError("光鸭未登录，无法重新整理")

        def operation():
            service = OrganizeCorrectionService()
            try:
                return service._execute_reorganize(
                    log_id, operation_token, version, frozen, confirmation_actor=confirmation_actor,
                )
            finally:
                service.close()

        return get_organize_manager().start_operation(
            "重新整理", f"日志 {log_id}", operation,
            dedupe_key=f"reorganize:{log_id}:{operation_token}",
        )

    def _verify_item(self, item: CorrectionItem) -> GuangYaFile:
        remote = self.client.file_info(item.file_id)
        if not remote:
            raise DirectoryScrapeConflictError("云端文件不存在或详情不可用，请先刷新云盘目录核对，不要重复提交整理。")
        if not (remote.file_id or "").strip():
            raise DirectoryScrapeConflictError("无法读取云端文件详情，请稍后刷新云盘目录重试。")
        if remote.file_id != item.file_id:
            raise DirectoryScrapeConflictError("云端文件详情不匹配，已停止整理，请核对当前文件。")
        if item.current_parent_id and remote.parent_id != item.current_parent_id:
            raise DirectoryScrapeConflictError("文件位置已变化，当前日志快照已过期；请查看同一文件的其它整理记录，或在当前云盘目录重新识别。")
        if item.current_name and remote.name != item.current_name:
            raise DirectoryScrapeConflictError("文件名已变化，当前日志快照已过期；请查看同一文件的其它整理记录，或在当前云盘目录重新识别。")
        if item.size and item.size != remote.size:
            raise DirectoryScrapeConflictError("文件大小与日志快照不一致，请刷新云盘详情并核对后重试。")
        if item.etag and item.etag != remote.etag:
            raise DirectoryScrapeConflictError("文件校验值与日志快照不一致，请刷新云盘详情并核对后重试。")
        return remote

    def _verify_items(self, items: list[CorrectionItem]) -> None:
        for item in items:
            self._verify_item(item)


    def _preflight_delete_items(self, items: list[CorrectionItem]) -> None:
        if organize_history_repo.pending_organize_recycle_verifications(
            file_ids=[item.file_id for item in items], limit=1,
        ):
            raise DirectoryScrapeConflictError("文件已有待核实的回收操作，请打开原整理日志核对")
        self._verify_items(items)
        directory_cache: dict[str, list[GuangYaFile]] = {}
        for item in items:
            parent_id = item.current_parent_id
            if parent_id not in directory_cache:
                directory_cache[parent_id] = self.client.list_dir(parent_id)
            entries = directory_cache[parent_id]
            if not any(entry.file_id == item.file_id for entry in entries):
                raise RuntimeError(f"删除对象扫描缺失: {item.current_name}")
            if not item.etag or (item.size or 0) <= 0:
                raise RuntimeError(f"GCID/size 歧义，禁止删除: {item.current_name}")
            matches = [
                entry for entry in entries
                if entry.etag == item.etag
                and (entry.size or 0) == (item.size or 0)
            ]
            if len(matches) != 1 or matches[0].file_id != item.file_id:
                raise RuntimeError(f"GCID/size 歧义，禁止删除: {item.current_name}")

    def _directory_targets(self, directory_ids: list[str], *, recreate: bool = True
                           ) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
        """只读解析原目录和成功恢复凭据；待重建目录保留原 ID，按父先子后排列。"""
        resolved: dict[str, str] = {}
        missing: dict[str, tuple[str, str]] = {}
        visiting: set[str] = set()

        def resolve(directory_id: str) -> str:
            if directory_id in resolved:
                return resolved[directory_id]
            if directory_id in visiting or len(visiting) >= 64:
                raise RuntimeError("回退目录凭据存在循环或过深，需人工核验")
            visiting.add(directory_id)
            with db.get_conn() as conn:
                audit = conn.execute(
                    "SELECT * FROM organize_delete_audit WHERE file_id=? ORDER BY id DESC LIMIT 1",
                    (directory_id,),
                ).fetchone()
                restored = conn.execute(
                    "SELECT * FROM organize_operation_steps WHERE action='restore_directory' "
                    "AND from_parent_id=? ORDER BY id DESC LIMIT 1", (directory_id,),
                ).fetchone()
            if audit is None or (not recreate and restored is None):
                # 清理只跟随已有恢复凭据；未由整理清理的目录不猜路径、不创建。
                result = directory_id
            else:
                if (audit['status'] != 'success' or audit['trigger'] not in (
                        'empty_dir_cleanup', 'download_staging_cleanup', 'correction_empty_dir_cleanup',
                        'return_to_source_empty_dir_cleanup', 'reorganize_empty_dir_cleanup') or not audit['parent_id'] or not audit['file_name']):
                    info = self.client.file_info(directory_id)
                    # 清理被阻止时原目录可能仍真实存在：保留原 ID 的既有送回契约，
                    # 但回收站详情不算存在，必须仍在其父目录成员中；此分支绝不建目录。
                    if (info is not None and info.is_dir and info.parent_id
                            and any(entry.file_id == directory_id and entry.is_dir and entry.name == info.name
                                    for entry in self.client.list_dir(info.parent_id))):
                        visiting.remove(directory_id)
                        resolved[directory_id] = directory_id
                        return directory_id
                    raise RuntimeError("原目录缺少完整的成功清理凭据，禁止猜测重建")
                name = str(audit['file_name'])
                if name in ('.', '..') or any(char in name for char in ('/', '\\', '\x00')):
                    raise RuntimeError("原目录清理凭据中的名称无效")
                parent_id = resolve(str(audit['parent_id']))
                children = []
                if parent_id not in missing:
                    parent = self.client.file_info(parent_id)
                    if parent_id != '0' and (parent is None or not parent.is_dir):
                        raise RuntimeError("回退目录的已知父目录不存在，禁止盲建")
                    children = self.client.list_dir(parent_id)
                original = next((entry for entry in children if entry.file_id == directory_id), None)
                if original is not None:
                    if not original.is_dir or original.name != name:
                        raise RuntimeError("原目录身份已经变化，禁止回退")
                    result = directory_id
                elif restored is not None:
                    if restored['status'] != 'success':
                        raise RuntimeError("上次目录恢复结果未知，必须人工核验，禁止重放")
                    result = resolve(str(restored['to_parent_id']))
                    if result in missing:
                        if missing[result] != (parent_id, name):
                            raise RuntimeError("已恢复目录的身份或位置已变化，禁止接管同名目录")
                    else:
                        current = self.client.file_info(result)
                        if (current is None or not current.is_dir or current.parent_id != parent_id
                                or current.name != name or not any(entry.file_id == result for entry in self.client.list_dir(parent_id))):
                            raise RuntimeError("已恢复目录的身份或位置已变化，禁止接管同名目录")
                else:
                    # 此处已核对成功的清理凭据及父目录内容。
                    info = file_info_or_none(self.client.file_info, directory_id)
                    if info is not None and (info.name != name or info.parent_id != str(audit['parent_id'])):
                        raise RuntimeError("原目录已被外部移动或改名，禁止猜测重建")
                    if any(entry.name == name for entry in children):
                        raise RuntimeError("回退路径存在无恢复凭据的同名条目，禁止合并或覆盖")
                    missing[directory_id] = (parent_id, name)
                    result = directory_id
            visiting.remove(directory_id)
            resolved[directory_id] = result
            return result

        for parent_id in directory_ids:
            resolve(parent_id)
        return resolved, missing

    def _restore_directory_targets(self, log_id: int, operation_token: str,
                                   directory_ids: list[str], *, recreate: bool = True) -> dict[str, str]:
        """只重建成功清理凭据中的目录；每次创建前复验父目录与同名占用。"""
        resolved, missing = self._directory_targets(directory_ids, recreate=recreate)
        for index, (directory_id, (parent_id, name)) in enumerate(missing.items(), start=1):
            parent_id = resolved[parent_id]
            parent = self.client.file_info(parent_id)
            if parent_id != '0' and (parent is None or not parent.is_dir):
                raise RuntimeError("回退目录的已知父目录不存在，禁止盲建")
            if any(entry.name == name for entry in self.client.list_dir(parent_id)):
                raise RuntimeError("回退路径存在无恢复凭据的同名条目，禁止合并或覆盖")
            step_id = organize_history_repo.add_organize_operation_step(
                log_id, operation_token + ':directories', index, 'restore_directory',
                file_id=directory_id, from_parent_id=directory_id, from_name=name,
                to_parent_id=parent_id, to_name=name, status='running',
            )
            try:
                result = self.client.create_dir(name, parent_id) or ''
                current = self.client.file_info(result) if result else None
                matches = [entry for entry in self.client.list_dir(parent_id) if entry.name == name]
                if (current is None or not current.is_dir or current.parent_id != parent_id
                        or current.name != name or len(matches) != 1 or matches[0].file_id != result):
                    raise RuntimeError("目录恢复的返回身份未确认，必须人工核验")
                with db.get_conn() as conn:
                    changed = conn.execute(
                        "UPDATE organize_operation_steps SET to_parent_id=?,status='success',finished_at=? "
                        "WHERE id=? AND status='running'", (result, db.now(), step_id),
                    )
                    if changed.rowcount != 1:
                        raise RuntimeError("目录恢复凭据未能可靠提交，必须人工核验")
                resolved[directory_id] = result
            except Exception as exc:
                organize_history_repo.finish_organize_operation_step(step_id, 'failed', str(exc))
                raise
        return {key: resolved.get(value, value) for key, value in resolved.items()}

    def _preflight_restore_targets(self, targets: list[tuple[CorrectionItem, str, str]]) -> None:
        """整组对象及可读目标先核验；不存在且有凭据的目录此处绝不创建。"""
        self._verify_items([item for item, _parent, _name in targets])
        resolved, missing = self._directory_targets([parent for _item, parent, _name in targets])
        self._verify_targets_available(
            [(item, resolved[parent], name) for item, parent, name in targets if resolved[parent] not in missing],
            allow_group_file_ids={item.file_id for item, _parent, _name in targets},
        )

    def _verify_targets_available(self, targets: list[tuple[CorrectionItem, str, str]],
                                  *, allow_group_file_ids: set[str] | None = None) -> None:
        cache: dict[str, list[GuangYaFile]] = {}
        allowed = allow_group_file_ids or set()
        for item, parent_id, name in targets:
            if parent_id not in cache:
                cache[parent_id] = self.client.list_dir(parent_id)
            conflict = next((
                entry for entry in cache[parent_id]
                if entry.name == name
                and entry.file_id != item.file_id and entry.file_id not in allowed
            ), None)
            if conflict:
                raise RuntimeError(
                    f"目标目录存在同名文件，纠偏操作禁止自动覆盖: {name} ({conflict.file_id})"
                )

    def _snapshot_after_rollback_failure(self, item: CorrectionItem, error: Exception) -> None:
        fields: dict[str, Any] = {"status": "rollback_failed", "error": str(error),
                  "current_parent_id": "", "current_name": ""}
        try:
            remote = self.client.file_info(item.file_id)
            if remote:
                fields.update(
                    current_parent_id=remote.parent_id,
                    current_name=remote.name,
                    size=remote.size,
                    etag=remote.etag,
                )
        except Exception as snapshot_exc:
            fields["error"] = f"{error}; 读取补偿后快照失败: {snapshot_exc}"
        db.update_organize_log_item(item.id, **fields)

    def _rollback_remote(self, item: CorrectionItem, *operation_locations: tuple[str, str]) -> None:
        restore_guangya_file(
            self.client,
            GuangYaFile(item.file_id, item.current_name, False, item.size, item.etag, item.current_parent_id),
            operation_locations=operation_locations,
        )

    def _verify_intermediate_location(self, item: CorrectionItem, expected: tuple[str, str]) -> None:
        original = (item.current_parent_id, item.current_name)
        # 写入确认可能早于详情更新。只等待旧位置消失，发现第三种位置立即停止。
        for delay in (0, 0.25, 0.5, 1, 2):
            if delay:
                time.sleep(delay)
            remote = self.client.file_info(item.file_id)
            if remote is None:
                continue
            if remote.file_id != item.file_id or remote.is_dir:
                break
            location = (remote.parent_id, remote.name)
            if location == expected:
                return
            if location != original:
                break
        raise DirectoryScrapeConflictError("无法核实上一步后的文件位置和名称，已停止后续写入，请人工核验")

    def _apply_transition(self, item: CorrectionItem, target_parent_id: str,
                          target_name: str, step_id: int, *,
                          rename_first: bool) -> AppliedTransition:
        # 整组预检后，目录准备或前序成员的写入仍可能让该快照过期。
        self._verify_item(item)
        original = current = (item.current_parent_id, item.current_name)
        intermediate = (original[0], target_name) if rename_first else (target_parent_id, original[1])
        for location in (intermediate, (target_parent_id, target_name)):
            if location == current:
                continue
            if current != original:
                try:
                    self._verify_intermediate_location(item, current)
                except Exception as exc:
                    self._snapshot_after_rollback_failure(item, exc)
                    raise
            try:
                if location[0] != current[0]:
                    self.client.move([item.file_id], location[0])
                else:
                    self.client.rename(item.file_id, location[1])
            except Exception as exc:
                try:
                    # 响应丢失时，请求可能已经提交，也可能停在上一个位置。
                    self._rollback_remote(item, current, location)
                except Exception as rollback_exc:
                    self._snapshot_after_rollback_failure(item, rollback_exc)
                    raise RuntimeError(f"{exc}; 当前文件补偿失败: {rollback_exc}") from exc
                raise
            current = location
        return AppliedTransition(
            item=item,
            before_parent_id=item.current_parent_id,
            before_name=item.current_name,
            after_parent_id=target_parent_id,
            after_name=target_name,
            step_id=step_id,
        )

    def _rollback_transitions(self, transitions: list[AppliedTransition]) -> None:
        for transition in reversed(transitions):
            try:
                self._rollback_remote(
                    transition.item,
                    (transition.after_parent_id, transition.after_name),
                )
                db.update_organize_log_item(
                    transition.item.id,
                    current_parent_id=transition.before_parent_id,
                    current_name=transition.before_name,
                    status="success", error="",
                )
                organize_history_repo.finish_organize_operation_step(
                    transition.step_id, "rolled_back", "批次后续步骤失败，已自动补偿"
                )
            except Exception as rollback_exc:
                self._snapshot_after_rollback_failure(transition.item, rollback_exc)
                organize_history_repo.finish_organize_operation_step(
                    transition.step_id, "rollback_failed", str(rollback_exc)
                )
                logger.error(f"纠偏回滚失败 {transition.item.file_id}: {rollback_exc}")

    def _failure_status(self, log_id: int, default: str) -> str:
        return "partial_failed" if any(
            row["status"] in {"rollback_failed", "deleted"}
            for row in db.list_organize_log_items(log_id)
        ) else default

    @staticmethod
    def _archive_cleanup_protected_ids(
        items: list[CorrectionItem], rules: OrganizeRules,
    ) -> tuple[set[str], str]:
        """返回送回源目录时绝不能删除的永久根目录。"""
        from app.modules.organize_tasks import _protected_organize_root_ids

        protected, error = _protected_organize_root_ids(rules)
        protected.update((item.original_parent_id or "").strip() for item in items)
        protected.discard("")
        return protected, error

    @staticmethod
    def _directory_belongs_to_target_root(
        directory: GuangYaFile,
        *,
        target_root_id: str,
        forbidden_ancestor_ids: set[str],
        read_directory,
    ) -> bool:
        """只接受祖先链仍明确到达目标根且未进入来源/保护子树的目录。"""
        normalized_target = (target_root_id or "").strip()
        if not normalized_target:
            return False
        current_id = (directory.file_id or "").strip()
        ancestor_id = (directory.parent_id or "").strip()
        visited = {current_id}
        for _ in range(32):
            if ancestor_id in forbidden_ancestor_ids:
                return False
            if ancestor_id == normalized_target:
                return True
            if not ancestor_id or ancestor_id in visited:
                return False
            visited.add(ancestor_id)
            ancestor = read_directory(ancestor_id)
            if (
                ancestor is None
                or not bool(getattr(ancestor, "is_dir", False))
                or str(getattr(ancestor, "file_id", "") or "") != ancestor_id
            ):
                return False
            next_parent = str(getattr(ancestor, "parent_id", "") or "").strip()
            if not next_parent or next_parent == ancestor_id:
                return False
            ancestor_id = next_parent
        return False

    def _capture_archive_cleanup_directories(
        self,
        *,
        detail: dict,
        items: list[CorrectionItem],
        rules: OrganizeRules,
    ) -> tuple[list[GuangYaFile], set[str], list[str]]:
        """在移动前记录本日志精确命中的目标叶目录及媒体根。

        只沿日志 ``new_path`` 能证明的媒体层级向上读取，最多清理
        ``Season N`` 和它的媒体根；分类、地区、年份和归档根永不进入候选。
        """
        protected, config_error = self._archive_cleanup_protected_ids(items, rules)
        if config_error:
            return [], protected, [
                "整理源目录配置异常，已跳过目标空目录清理以保证安全"
            ]

        raw_path = str(detail.get("new_path") or "").replace("\\", "/")
        path_parts = [part.strip() for part in raw_path.split("/") if part.strip()]
        directory_parts = path_parts[:-1]
        if not directory_parts:
            return [], protected, []

        leaf_name = directory_parts[-1]
        has_season_layer = bool(
            str(detail.get("media_type") or "") == "tv"
            and (
                detail.get("season") is not None
                or leaf_name.casefold() == "specials"
                or re.fullmatch(r"(?i)season\s+\d+", leaf_name)
            )
        )
        media_root_index = -2 if has_season_layer else -1
        if len(directory_parts) < abs(media_root_index):
            return [], protected, [
                "整理目标路径缺少可验证的媒体目录层级，空目录已安全保留"
            ]
        media_root_name = directory_parts[media_root_index]
        identity_marker = Organizer._identity_marker(media_root_name)
        tmdb_id = str(detail.get("tmdb_id") or "").strip()
        provider = str(detail.get("provider") or "").strip().lower()
        external_id = str(detail.get("external_id") or "").strip()
        if not provider and tmdb_id:
            provider = "tmdb"
        if not external_id:
            external_id = tmdb_id
        expected_marker = Organizer._match_identity_tag(MatchResult(
            tmdb_id=tmdb_id,
            provider=provider,
            external_id=external_id,
        )).casefold()
        if (
            not expected_marker
            or not identity_marker
            or identity_marker != expected_marker
        ):
            return [], protected, [
                "整理目标路径缺少匹配的媒体身份标识，空目录已安全保留"
            ]
        cleanup_levels = min(len(directory_parts), 2 if has_season_layer else 1)
        file_info = getattr(self.client, "file_info", None)
        if not callable(file_info):
            return [], protected, [
                "云盘接口无法核验整理目标目录，已安全保留空目录"
            ]
        target_root_id = (rules.target_dir_id or "").strip()
        if not target_root_id:
            return [], protected, [
                "整理目标根目录配置为空，已安全保留空目录"
            ]

        snapshot_cache: dict[str, GuangYaFile] = {}

        def read_directory(directory_id: str) -> GuangYaFile | None:
            cached = snapshot_cache.get(directory_id)
            if cached is not None:
                return cached
            current = self.client.file_info(directory_id)
            if (
                current is None
                or not bool(getattr(current, "is_dir", False))
                or str(getattr(current, "file_id", "") or "") != directory_id
            ):
                return None
            snapshot_cache[directory_id] = current
            return current

        ancestry_cache: dict[str, bool] = {}
        forbidden_ancestor_ids = protected - {target_root_id}

        def belongs_to_target_root(media_root: GuangYaFile) -> bool:
            media_root_id = (media_root.file_id or "").strip()
            if media_root_id not in ancestry_cache:
                ancestry_cache[media_root_id] = self._directory_belongs_to_target_root(
                    media_root,
                    target_root_id=target_root_id,
                    forbidden_ancestor_ids=forbidden_ancestor_ids,
                    read_directory=read_directory,
                )
            return ancestry_cache[media_root_id]

        captured: list[GuangYaFile] = []
        seen: set[str] = set()
        warnings: list[str] = []
        target_parent_ids = list(dict.fromkeys(
            (item.current_parent_id or "").strip() for item in items
            if (item.current_parent_id or "").strip()
        ))
        for leaf_id in target_parent_ids:
            current_id = leaf_id
            branch: list[GuangYaFile] = []
            for level in range(cleanup_levels):
                if not current_id or current_id in protected:
                    break
                expected_name = directory_parts[-1 - level]
                try:
                    current = read_directory(current_id)
                except Exception as exc:
                    logger.warning(
                        "纠偏前读取旧归档目录失败 level=%s type=%s",
                        level, type(exc).__name__,
                    )
                    warnings.append("无法核验部分整理目标目录，已安全保留")
                    break
                if current is None or (current.name or "") != expected_name:
                    warnings.append("整理目标目录与日志快照不一致，已安全保留")
                    break
                branch.append(current)
                next_parent = (current.parent_id or "").strip()
                if not next_parent or next_parent == current_id:
                    break
                current_id = next_parent
            if len(branch) != cleanup_levels:
                continue
            try:
                belongs = belongs_to_target_root(branch[-1])
            except Exception as exc:  # noqa: BLE001 - 收尾核验失败仅保留目录，不阻止纠偏。
                logger.warning("核验旧归档祖先失败 type=%s", type(exc).__name__)
                warnings.append("无法核验整理目标目录的祖先，已安全保留")
                continue
            if not belongs:
                warnings.append("整理目标目录不属于当前整理目标根，已安全保留")
                continue
            for current in branch:
                directory_id = (current.file_id or "").strip()
                if directory_id in seen:
                    continue
                captured.append(current)
                seen.add(directory_id)
        return captured, protected, list(dict.fromkeys(warnings))

    def _cleanup_empty_directories(
        self,
        *,
        log_id: int,
        directories: list[GuangYaFile],
        protected: set[str],
        target_root_id: str | None = None,
        trigger: str = "return_to_source_empty_dir_cleanup",
        directory_log_ids: dict[str, int] | None = None,
    ) -> tuple[int, list[str]]:
        """统一回收已捕获的空目录；归档纠偏额外要求仍在原目标根下。"""
        from app.modules.download_staging_cleanup import assert_guangya_download_delete_allowed
        from app.modules.organize_tasks import _protected_organize_root_ids

        audit_owners = directory_log_ids or {}
        if not directories:
            return 0, []
        delete_empty = getattr(self.client, "delete_empty_directory", None)
        guarded_capability = getattr(
            self.client, "supports_guarded_empty_directory_delete", None
        )
        if guarded_capability is None:
            guarded_capability = getattr(
                self.client, "supports_atomic_empty_directory_delete", None
            )
        if not callable(delete_empty) or guarded_capability is not True:
            audit_failed = False
            for snapshot in directories:
                directory_id = (snapshot.file_id or "").strip()
                if not directory_id or directory_id in protected:
                    continue
                try:
                    record_blocked_delete(
                        trigger=trigger,
                        reason="当前 Provider 不支持带版本与空目录复核的回收站删除",
                        candidate=DeleteCandidate(
                            file_id=directory_id,
                            name=(snapshot.name or "整理目标空目录"),
                            parent_id=(snapshot.parent_id or ""),
                            gcid=(snapshot.etag or ""),
                        ),
                        organize_log_id=audit_owners.get(directory_id, log_id),
                    )
                except Exception as exc:
                    audit_failed = True
                    logger.warning(
                        "记录送回空目录保留审计失败 type=%s",
                        type(exc).__name__,
                    )
            warnings = [
                "当前云盘接口不支持安全的空目录回收站清理，整理目标目录已保留"
            ]
            if audit_failed:
                warnings.append("目标空目录保留审计写入失败，请查看服务日志")
            return 0, warnings

        # 同一媒体目录可能同时包含本日志留下的多个季目录。先按候选链深度
        # 删除所有叶目录，再重新检查媒体根，避免根目录因过早检查而残留。
        unique_directories: list[GuangYaFile] = []
        directory_by_id: dict[str, GuangYaFile] = {}
        for snapshot in directories:
            directory_id = (snapshot.file_id or "").strip()
            if not directory_id or directory_id in directory_by_id:
                continue
            directory_by_id[directory_id] = snapshot
            unique_directories.append(snapshot)

        def candidate_depth(snapshot: GuangYaFile) -> int:
            depth = 0
            seen_ids = {(snapshot.file_id or "").strip()}
            parent_id = (snapshot.parent_id or "").strip()
            while parent_id in directory_by_id and parent_id not in seen_ids:
                depth += 1
                seen_ids.add(parent_id)
                parent_id = (
                    directory_by_id[parent_id].parent_id or ""
                ).strip()
            return depth

        ordered_directories = [
            snapshot for _, snapshot in sorted(
                enumerate(unique_directories),
                key=lambda pair: (-candidate_depth(pair[1]), pair[0]),
            )
        ]
        atomic_capability = getattr(
            self.client, "supports_atomic_empty_directory_delete", None
        )
        cleanup_strategy = (
            "Provider 原子校验后移入回收站"
            if atomic_capability is True
            else "双重版本与空目录复核后移入回收站"
        )

        cleaned = 0
        warnings: list[str] = []
        for snapshot in ordered_directories:
            directory_id = (snapshot.file_id or "").strip()
            if not directory_id or directory_id in protected:
                continue
            try:
                if self.client.list_dir(directory_id):
                    record_blocked_delete(
                        trigger=trigger,
                        reason="目录仍含其他内容，已保留",
                        candidate=DeleteCandidate(
                            file_id=directory_id,
                            name=(snapshot.name or "整理目标目录"),
                            parent_id=(snapshot.parent_id or ""),
                            gcid=(snapshot.etag or ""),
                        ),
                        organize_log_id=audit_owners.get(directory_id, log_id),
                    )
                    warnings.append("部分整理目标目录仍含其他内容，已保留")
                    continue
                current = self.client.file_info(directory_id)
                if (
                    current is None
                    or not bool(getattr(current, "is_dir", False))
                    or str(getattr(current, "file_id", "") or "") != directory_id
                    or str(getattr(current, "name", "") or "") != (snapshot.name or "")
                    or str(getattr(current, "parent_id", "") or "")
                    != (snapshot.parent_id or "")
                ):
                    raise RuntimeError("目录身份或位置已变化")
                expected_etag = str(getattr(current, "etag", "") or "")
                try:
                    expected_updated_at = max(
                        0, int(getattr(current, "updated_at", 0) or 0)
                    )
                except (TypeError, ValueError):
                    expected_updated_at = 0
                if not expected_etag and expected_updated_at <= 0:
                    raise RuntimeError("目录缺少可验证版本")
                normalized_target_root = (target_root_id or "").strip()
                if target_root_id is not None and not self._directory_belongs_to_target_root(
                    current,
                    target_root_id=normalized_target_root,
                    forbidden_ancestor_ids=protected - {normalized_target_root},
                    read_directory=self.client.file_info,
                ):
                    raise RuntimeError("目录已不属于当前整理目标根")
                def delete_current_directory(
                    current_id=directory_id, current_etag=expected_etag,
                    current_updated_at=expected_updated_at,
                ):
                    # 审计写入期间下载请求也可能改绑目录，旧保护快照不能继续授权。
                    try:
                        live_protected, error = _protected_organize_root_ids(OrganizeRules.from_config())
                        if error or current_id in live_protected:
                            raise RuntimeError(error or "目录已成为受保护根，已停止清理")
                        live_directory = self.client.file_info(current_id)
                        if live_directory is None or not live_directory.is_dir:
                            raise RuntimeError("目录身份无法确认，已停止清理")
                        assert_guangya_download_delete_allowed(self.client, live_directory)
                    except Exception as exc:
                        # 只读校验失败应记为 blocked，不能伪报已发起的未知删除。
                        setattr(exc, "provider_write_not_started", True)
                        raise
                    return delete_empty(
                        current_id, expected_etag=current_etag,
                        expected_updated_at=current_updated_at,
                    )

                execute_recycle_bin_delete(
                    self.client,
                    trigger=trigger,
                    reason=(
                        "回收本次明确操作移空的媒体目录；"
                        f"{cleanup_strategy}"
                    ),
                    candidate=DeleteCandidate(
                        file_id=directory_id,
                        name=(current.name or "整理目标空目录"),
                        parent_id=(current.parent_id or ""),
                        gcid=expected_etag,
                    ),
                    organize_log_id=audit_owners.get(directory_id, log_id),
                    safe_failure_message="目标目录状态已变化，已安全保留",
                    delete_operation=delete_current_directory,
                )
                cleaned += 1
            except Exception as exc:
                logger.warning(
                    "纠偏后清理旧归档空目录失败 type=%s",
                    type(exc).__name__,
                )
                warnings.append("部分整理目标空目录未能清理，目录已安全保留")
        return cleaned, list(dict.fromkeys(warnings))

    def _strm_changes(self, transitions: list[AppliedTransition]) -> list[dict]:
        """只沿本次文件的前后祖先链定位来源；在清理空目录前调用。"""
        sources, error = configured_strm_source_plans()
        if error or not sources:
            raise ValueError(error or "未配置 STRM 同步来源")
        source_ids = {source["id"] for source in sources}
        directories: dict[str, GuangYaFile] = {}

        def locations(parent_id: str) -> dict[str, str]:
            found: dict[str, str] = {}
            parts: list[str] = []
            visited: set[str] = set()
            while True:
                if not parent_id or parent_id in visited:
                    raise ValueError("无法核验 STRM 来源目录链")
                visited.add(parent_id)
                if parent_id in source_ids:
                    found[parent_id] = "/".join(reversed(parts))
                if parent_id == "0":
                    return found
                if parent_id not in directories:
                    directory = self.client.file_info(parent_id)
                    if directory is None or not directory.is_dir or directory.file_id != parent_id:
                        raise ValueError("无法读取 STRM 来源目录，未扩大同步范围")
                    directories[parent_id] = directory
                directory = directories[parent_id]
                parts.append(safe_path_component(directory.name))
                parent_id = directory.parent_id

        changes: list[dict] = []
        for transition in transitions:
            item = transition.item
            # 确认执行后的身份，不使用执行前的文件名/父目录生成 STRM。
            self._verify_item(replace(item, current_parent_id=transition.after_parent_id,
                                      current_name=transition.after_name))
            before = locations(transition.before_parent_id)
            after = locations(transition.after_parent_id)
            kind = "video" if item.role == "video" else "metadata"
            for source_id in sorted(before.keys() | after.keys()):
                changes.append({
                    "source_id": source_id, "kind": kind, "file_id": item.file_id,
                    "action": "upsert" if source_id in after else "remove",
                    "rel_dir": after.get(source_id, before.get(source_id, "")),
                    "parent_id": transition.after_parent_id, "name": transition.after_name,
                    "etag": item.etag, "size": item.size,
                })
        return changes

    def _run_post_actions(
        self,
        *,
        items: list[CorrectionItem],
        rules: OrganizeRules,
        transitions: list[AppliedTransition],
        correction: dict | None = None,
    ) -> list[str]:
        warnings: list[str] = []
        stats: dict = {"strm": {
            "ok": True, "skipped": True, "reason": "无变更" if rules.link_strm else "未启用",
        }}
        linked = False
        if rules.link_strm and transitions:
            try:
                changes = self._strm_changes(transitions)
                if changes:
                    if correction:
                        try:
                            linked = organize_confirmations_repo.register_reorganized_downstream(
                                **correction, downstream={"strm": "等待 STRM 提交", "media_refresh": "等待 STRM 完成",
                                                          "partial": False, "error": ""},
                                notify=rules.notify_enabled and rules.library_notify,
                                strm_changes=changes,
                            )
                        except Exception as exc:
                            logger.warning("纠正后续回执绑定失败 type=%s", type(exc).__name__)
                            warnings.append("纠正回执暂无法关联原确认组")
                        if linked:
                            for change in changes:
                                change[organize_confirmations_repo.CORRECTION_STRM_KEY] = {
                                    **correction, "change_count": len(changes),
                                }
                    stats = {"moved": len(transitions), "strm_changes": changes}
                    Organizer._post_organize_link(stats, rules, sync_mode="fast")
            except Exception as exc:
                stats["strm"] = {"ok": False, "error": str(exc)}
            if error := organize_strm_error(stats):
                warnings.append(f"云端操作已完成，STRM/Jellyfin 后处理未受理：{error}")
        if correction:
            downstream = organize_handoff_downstream(stats)
            try:
                if linked:
                    # 零延迟调度可能已回执；仓储拒绝让排队回执覆盖真实运行。
                    organize_confirmations_repo.update_reorganized_downstream(**correction, downstream=downstream)
                else:
                    organize_confirmations_repo.register_reorganized_downstream(
                        **correction, downstream=downstream, notify=rules.notify_enabled and rules.library_notify,
                    )
            except Exception as exc:
                logger.warning("纠正后续回执保存失败 type=%s", type(exc).__name__)
                warnings.append("纠正后续回执暂无法保存")
        return warnings

    def _staging_request_snapshot(self, source_dir_id: str) -> dict | None:
        from app.repositories.download_staging import list_staging_cleanup_requests

        rows = list_staging_cleanup_requests(source_id=source_dir_id) if source_dir_id else []
        return rows[0] if len(rows) == 1 else None

    def _verified_download_recovery(self, expected: dict | None) -> dict | None:
        if expected is None:
            return None
        from app.modules.download_staging_cleanup import _empty_tree, _RetainDirectory, cleanup_report
        from app.repositories.download_staging_reconcile import (
            reorganized_source_evidence,
        )

        members = reorganized_source_evidence(str(expected['gy_target_dir']))
        if not members:
            raise _RetainDirectory("protected", "原下载仍有未完成或缺少凭据的媒体组，已保留目录，请核对整理日志")
        # 文件 ID、位置、名称、大小和 etag 都需与已提交成员一致；不能只信 success。
        for member in members:
            remote = self._verify_item(self._to_item(member))
            if (remote.is_dir or remote.size != member['size']
                    or (remote.etag or '').lower() != str(member['etag']).lower()):
                raise _RetainDirectory("unavailable", "未能核实重新整理后的云端文件，已保留目录，请核对文件版本")
        # 复用现有严格空树扫描，不让未记日志的残留、分页/身份异常被成功记录掩盖。
        _empty_tree(self.client, expected, set(), cleanup_report())
        return {'request': expected, 'members': members}

    def _finalize_reorganized_source(
        self, source_dir_id: str, rules: OrganizeRules, *, request_snapshot: dict | None = None,
        cleanup_source: bool, transitions: list[AppliedTransition], stats: dict,
        correction_confirmation_id: str,
    ) -> list[str]:
        """成功提交后闭环旧确认，并复用现有来源/下载隔离目录收尾。"""
        from app.modules.download_staging_cleanup import _RetainDirectory, source_inside_protected_staging
        from app.modules.organize_confirmations import _cleanup_confirmed_source, _finalize_confirmed_downloads
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.repositories.download_staging import list_staging_cleanup_requests
        from app.repositories.organize_history import reconcile_reorganized_confirmations

        source_dir_id = (source_dir_id or "").strip()
        if not source_dir_id:
            return []
        warnings: list[str] = []
        try:
            video = next(step for step in transitions if step.item.role == "video")
            recovery = self._verified_download_recovery(request_snapshot)
            tokens = reconcile_reorganized_confirmations(
                [source_dir_id], file_ids=[video.item.file_id], recovery=recovery,
                correction_confirmation_id=correction_confirmation_id,
            )
            # 已入库作品纠正的是当前归档位置，不应重读早已清理的下载根。
            # 尚有确认/失败下载恢复工作时，仍走原有严格下载收尾。
            if not cleanup_source and not tokens and request_snapshot is None:
                return []
            # 必须在持久收尾可能删除 staging 根之前判定来源归属；通用扫描
            # 永不绕过下载确认、请求身份或结果未知的删除保护。
            staging_ids = set(download_requests_repo.list_protected_guangya_staging_ids())
            staging_source = source_dir_id in staging_ids or (
                rules.clean_empty and source_inside_protected_staging(
                    self.client, source_dir_id, staging_ids,
                )
            )
            for token in tokens:
                confirmation = organize_confirmations_repo.get_organize_confirmation(token)
                assert confirmation is not None
                _finalize_confirmed_downloads(
                    json.loads(confirmation["payload_json"]), self.client, stats, rules,
                    confirmation_token=token,
                )
            if staging_source and not tokens:
                # 普通整理/冲突跳过后可能没有确认卡；只收尾原本已完成的下载，
                # 无成功确认依据的 requires_manual 仍由原安全规则保护。
                rows = list_staging_cleanup_requests(source_id=source_dir_id)
                completed = [row for row in rows if row.get("organize_status") == "completed"]
                if completed:
                    report = OrganizeTaskManager._cleanup_download_staging(
                        self.organizer.client, [int(row["id"]) for row in completed],
                        [{"id": str(row["gy_target_dir"]), "name": str(row["gy_staging_name"])}
                         for row in completed], rules=rules,
                    )
                    for reason in report.get("reasons", []):
                        Organizer._append_reason(stats, "empty_dir_cleanup_reasons", reason, limit=8)
            if (cleanup_source and rules.clean_empty and not staging_source
                    and video.before_parent_id != video.after_parent_id):
                cleanup_source_id = self._restore_directory_targets(
                    0, "", [source_dir_id], recreate=False,
                )[source_dir_id]
                # 退回后原目录可能已用新 ID 重建。以本次提交的移动步骤为准，
                # 不递归扫描来源的兄弟目录，也不依赖是否启用 STRM。
                stats["moved"] = 1
                _cleanup_confirmed_source(
                    {"source_dir_id": cleanup_source_id, "source_parent_id": video.before_parent_id},
                    self.organizer, rules, stats,
                    departed_targets={step.item.file_id: step.after_parent_id for step in transitions},
                )
        except _RetainDirectory as exc:
            warnings.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - 收尾失败不能回滚已持久化的整理结果。
            reason = (
                f"{exc}（{exc.operation}）"
                if isinstance(exc, GuangYaReadRejected) else type(exc).__name__
            )
            logger.warning("重新整理后源目录收尾失败: %s", reason)
            warnings.append(f"源目录收尾失败，已保留未删除目录: {reason}")
        warnings.extend(stats.get("empty_dir_cleanup_reasons", []))
        return warnings

    def _notify_reorganize_result(
        self,
        preview: dict,
        items: list[CorrectionItem],
        rules: OrganizeRules | None = None,
    ) -> list[str]:
        """人工纠偏提交成功后发送媒体卡片；失败只返回 warning。"""
        if rules is not None and not (rules.notify_enabled and rules.library_notify):
            return []
        warnings: list[str] = []
        try:
            from app.modules.telegram_notification_center import (
                publish_notification_event,
            )
            from app.modules.telegram_notification_policy import (
                NotificationImportance,
                NotificationTopic,
            )
            from app.notifier import build_media_events
            match = preview.get("match") or {}
            video = self._video(items)
            parsed = self.organizer._parse_media_fields(
                video.original_name or video.current_name
            )
            if preview.get("season") is not None:
                parsed["season"] = preview.get("season")
            if preview.get("episode") is not None:
                parsed["episode"] = preview.get("episode")
            media_item = {
                "title": match.get("title"), "year": match.get("year"),
                "media_type": match.get("media_type"), "tmdb_id": match.get("tmdb_id"),
                "provider": match.get("provider"), "external_id": match.get("external_id"),
                "season": parsed.get("season"), "episode": parsed.get("episode"),
                "source": "光鸭云盘 · 人工识别", "category": preview.get("target_path"),
                "filename": preview.get("file_name"), "size": video.size,
            }
            events = build_media_events([media_item])
            logical_base = str(
                preview.get("operation_token")
                or preview.get("log_id")
                or getattr(video, "log_id", "")
                or getattr(video, "file_id", "")
                or time.time_ns()
            )
            accepted = bool(events)
            for index, event in enumerate(events, start=1):
                accepted = bool(publish_notification_event(
                    f"organize-correction:{logical_base}:{index}",
                    event,
                    topic=NotificationTopic.ORGANIZE,
                    importance=NotificationImportance.RESULT,
                    topic_enabled=True,
                )) and accepted
            if not accepted:
                warnings.append("人工识别媒体通知发送失败")
        except Exception as exc:
            warnings.append(f"人工识别媒体通知发送失败: {exc}")
            logger.warning(warnings[-1])
        return warnings

    def _execute_reorganize(
        self, log_id: int, operation_token: str, expected_version: int, preview: dict, *,
        confirmation_actor: str = "human",
        deferred_download_finalizers: dict[str, Callable[[], list[str]]] | None = None,
    ) -> dict:
        items = self._load_items(log_id)
        if [(item.id, item.file_id, item.role, item.current_parent_id, item.current_name) for item in items] != [
            (item["item_id"], item["file_id"], item["role"], item["from_parent_id"], item["from_name"])
            for item in preview["items"]
        ]:
            raise DirectoryScrapeConflictError("纠正文件快照已变化，请重新预览")
        self._verify_items(items)
        owner = preview.get("confirmation_id", "")
        detail = self.detail(log_id, confirmation_id=owner) if owner else self.detail(log_id)
        current_rules = self._rules_for_log(detail)
        if organize_rules_snapshot_changes(preview["rules_snapshot"], current_rules):
            raise DirectoryScrapeStateError("整理规则已变化，请重新预览并确认")
        rules = restore_organize_rules_snapshot(preview["rules_snapshot"], trusted_rules=current_rules)
        self._verify_target_identity(MatchResult(**preview["match"]), preview["target_path"])
        before = organize_history_repo.capture_organize_business_snapshot(log_id)
        previous_log = db.get_organize_log(log_id)
        assert previous_log is not None
        # 回退可能回到上一部作品的归档，也可能回到最初来源；用恢复后的
        # 业务路径和目标父目录区分，不能把所有 reverted 都当成原始来源。
        already_archived = previous_log["status"] == "success" or bool(
            previous_log["status"] == "reverted" and previous_log["new_path"]
            and previous_log["current_parent_id"]
            and previous_log["current_parent_id"] == previous_log["target_parent_id"]
            and previous_log["current_parent_id"] != previous_log["original_parent_id"]
        )
        cleanup_directories, cleanup_protected, cleanup_warnings = ([], set(), [])
        source_dir_id = str(previous_log['source_dir_id'] or '')
        from app.repositories.download_staging_reconcile import (
            can_verify_reorganized_request,
        )

        staging_request = self._staging_request_snapshot(source_dir_id)
        request_snapshot = staging_request if staging_request and can_verify_reorganized_request(staging_request) else None
        match = preview["match"]
        release_parse = self._decode_release_parse(before["log"].get("release_parse_json")) or {}
        raw_name = self._video(items).original_name
        original_context = release_parse.get("recognition_parent_path")
        tmdb_lock = None
        if (confirmation_actor != "agent" and str(match.get("provider") or "tmdb").strip().lower() == "tmdb"
                and isinstance(original_context, str) and original_context.strip()):
            parent, media_type, season = TMDBScraper._lock_context(raw_name, original_context, match["media_type"])
            if parent:
                tmdb_lock = {
                    "raw_name": raw_name, "parent_path": parent, "media_type": media_type, "season": season,
                    "tmdb_id": match["tmdb_id"], "title": match["title"], "year": match["year"],
                }
        if preview.get("manual_position") is not None:
            release_parse["manual_position"] = dict(preview["manual_position"])
        elif match["media_type"] != "tv":
            release_parse.pop("manual_position", None)
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if organize_history_repo.has_organize_recycle_operation(log_id, operation_token, conn=conn):
                raise DirectoryScrapeConflictError("原回收令牌已使用，请重新预览并确认新操作")
            # 同一确认单可从运行恢复到待选季。旧预览即使日志版本未变化，也不能沿用默认季号写入。
            correction_confirmation_id, manual_candidate_index = self._reorganize_confirmation(
                log_id, previous_log["status"], expected=owner, conn=conn,
                missing_season=match["media_type"] == "tv" and not preview.get("_season_selected"),
            )
            if manual_candidate_index != preview.get("_manual_candidate_index"):
                raise DirectoryScrapeConflictError("原待确认组的人工选择已变化，请重新预览")
            if not correction_confirmation_id and previous_log["status"] != "manual":
                correction_confirmation_id = organize_confirmations_repo.previous_correction_confirmation(
                    conn, log_id, str(previous_log["operation_token"] or ""),
                )
            if not correction_confirmation_id and staging_request:
                correction_confirmation_id = organize_confirmations_repo.staging_correction_confirmation(
                    conn, log_id, staging_request,
                )
            if not db.claim_organize_log_operation(
                log_id, operation_token, "reorganizing", tuple(REORGANIZE_STATUSES), expected_version, _conn=conn,
            ):
                raise RuntimeError("日志状态或版本已变化，请刷新后重试")
        if correction_confirmation_id:
            before["correction_confirmation_id"] = correction_confirmation_id
        created_dirs: list[GuangYaFile] = []
        completed: list[AppliedTransition] = []
        step_id: int | None = None
        try:
            target_id = self.organizer._ensure_dir_chain(
                preview["target_root_id"] or "0", preview["target_path"], created=created_dirs,
            )
            targets = [(item, target_id, planned["to_name"]) for item, planned in zip(items, preview["items"])]
            self._verify_targets_available(targets)
            vacated_items = [item for item in items if item.current_parent_id != target_id]
            if rules.clean_empty and already_archived and vacated_items:
                cleanup_directories, cleanup_protected, cleanup_warnings = (
                    self._capture_archive_cleanup_directories(
                        detail=dict(previous_log), items=vacated_items, rules=rules,
                    )
                )
            for step_index, (item, planned) in enumerate(zip(items, preview["items"]), start=1):
                step_id = organize_history_repo.add_organize_operation_step(
                    log_id, operation_token, step_index, "move_rename",
                    file_id=item.file_id, from_parent_id=item.current_parent_id,
                    from_name=item.current_name, to_parent_id=target_id,
                    to_name=planned["to_name"], status="running",
                    # 每次操作只存一份完整前像，不按成员数量二次复制。
                    state_before=before if step_index == 1 else None,
                )
                try:
                    transition = self._apply_transition(item, target_id, planned["to_name"], step_id, rename_first=False)
                    completed.append(transition)
                    db.update_organize_log_item(
                        item.id, current_parent_id=target_id, current_name=planned["to_name"],
                        target_parent_id=target_id, target_name=planned["to_name"], status="success", error="",
                    )
                    organize_history_repo.finish_organize_operation_step(step_id, "success")
                except Exception as exc:
                    organize_history_repo.finish_organize_operation_step(step_id, "failed", str(exc))
                    raise
            learning_warning = organize_history_repo.complete_organize_reorganization(
                log_id, operation_token, before, tmdb_lock=tmdb_lock, confirmation_actor=confirmation_actor,
                current_parent_id=target_id, current_name=preview["file_name"], target_parent_id=target_id,
                new_path=preview["target_path"] + "/" + preview["file_name"], tmdb_id=match["tmdb_id"],
                provider=str(match.get("provider") or ""), external_id=str(match.get("external_id") or ""),
                media_type=match["media_type"], title=match["title"], year=match["year"],
                season=preview.get("season") if match["media_type"] == "tv" else None,
                episode=preview.get("episode") if match["media_type"] == "tv" else None,
                release_parse_json=json.dumps(release_parse, ensure_ascii=False),
            )
        except Exception as exc:
            self._rollback_transitions(completed)
            if completed and self._failure_status(log_id, "failed") != "partial_failed":
                try:
                    if not organize_history_repo.restore_organize_business_snapshot(log_id, before):
                        raise RuntimeError("重整失败后的业务前像未恢复")
                except Exception as restore_exc:
                    for transition in completed:
                        db.update_organize_log_item(
                            transition.item.id, status="rollback_failed",
                            error=f"业务前像恢复失败，必须人工核验: {type(restore_exc).__name__}",
                        )
            failure_status = self._failure_status(log_id, "failed")
            if failure_status != "partial_failed":
                self.organizer._cleanup_created_dirs(
                    created_dirs, target_root_id=preview["target_root_id"],
                    source_root_id=previous_log["source_dir_id"] or "", trigger="correction_empty_dir_cleanup",
                )
            if step_id is None and correction_confirmation_id:
                organize_history_repo.release_unstarted_correction(previous_log, operation_token)
            else:
                db.update_organize_log(log_id, status=failure_status, error=str(exc))
            raise
        post_warnings = self._run_post_actions(
            items=items, rules=rules, transitions=completed,
            correction={"confirmation_id": correction_confirmation_id,
                        "log_id": log_id, "operation_token": operation_token} if correction_confirmation_id else None,
        )
        if learning_warning:
            post_warnings.append(learning_warning)
        elif tmdb_lock is not None:
            try:
                self.scraper.record_confirmation_knowledge(
                    raw_name, match["tmdb_id"], match["title"], match["year"], match["media_type"], str(tmdb_lock["parent_path"]),
                )
            except Exception as exc:
                logger.warning("人工识别关联知识保存失败 log_id=%s type=%s", log_id, type(exc).__name__)
                post_warnings.append("人工识别关联知识暂未保存，映射锁和重整结果已保存")
        empty_dirs_cleaned, directory_warnings = self._cleanup_empty_directories(
            log_id=log_id, directories=cleanup_directories,
            protected=cleanup_protected | {target_id}, target_root_id=rules.target_dir_id,
            trigger="reorganize_empty_dir_cleanup",
        )
        warnings = [*cleanup_warnings, *directory_warnings, *post_warnings]
        source_stats: dict = {}
        finalize = partial(
            self._finalize_reorganized_source, source_dir_id, rules,
            request_snapshot=request_snapshot, cleanup_source=not already_archived,
            transitions=completed, stats=source_stats,
            correction_confirmation_id=correction_confirmation_id,
        )
        if request_snapshot is not None and deferred_download_finalizers is not None:
            # 同一隔离下载等本批文件都有结果，再按首次成功操作的原请求复核一次。
            deferred_download_finalizers.setdefault(source_dir_id, finalize)
        else:
            warnings.extend(finalize())
            empty_dirs_cleaned += int(source_stats.get("empty_dirs_cleaned") or 0)
        warnings.extend(self._notify_reorganize_result(preview, items, rules))
        return {
            "success": True, "log_id": log_id, "target_dir_id": target_id,
            "item_count": len(items), "empty_dirs_cleaned": empty_dirs_cleaned,
            "warnings": list(dict.fromkeys(warnings)),
        }

    def return_to_source(self, log_id: int, operation_token: str,
                         expected_version: int) -> dict:
        detail = self.detail(log_id)
        if not detail["allowed_actions"]["return_to_source"]:
            raise ValueError(detail.get("safety_notice") or "当前状态不能送回源目录")
        items = self._load_items(log_id)
        targets = [(item, item.original_parent_id, item.original_name) for item in items]
        self._preflight_restore_targets(targets)
        rules = OrganizeRules.from_config()
        cleanup_directories, cleanup_protected, cleanup_warnings = (
            self._capture_archive_cleanup_directories(
                detail=detail, items=items, rules=rules,
            )
        )
        if not db.claim_organize_log_operation(
            log_id, operation_token, "returning", tuple(RETURN_STATUSES), expected_version,
        ):
            raise RuntimeError("日志状态或版本已变化，请刷新后重试")
        completed: list[AppliedTransition] = []
        try:
            restored = self._restore_directory_targets(
                log_id, operation_token, [parent for _item, parent, _name in targets],
            )
            self._verify_targets_available(
                [(item, restored[parent], name) for item, parent, name in targets],
                allow_group_file_ids={item.file_id for item in items},
            )
            for index, item in enumerate(items, start=1):
                parent_id = restored[item.original_parent_id]
                step_id = organize_history_repo.add_organize_operation_step(
                    log_id, operation_token, index, "return_to_source",
                    file_id=item.file_id, from_parent_id=item.current_parent_id,
                    from_name=item.current_name, to_parent_id=parent_id,
                    to_name=item.original_name, status="running",
                )
                try:
                    transition = self._apply_transition(
                        item, parent_id, item.original_name, step_id,
                        rename_first=True,
                    )
                    completed.append(transition)
                    db.update_organize_log_item(
                        item.id, current_parent_id=parent_id,
                        current_name=item.original_name, status="success", error="",
                    )
                    organize_history_repo.finish_organize_operation_step(step_id, "success")
                except Exception as exc:
                    organize_history_repo.finish_organize_operation_step(step_id, "failed", str(exc))
                    raise
            video = self._video(items)
            if not db.update_organize_log(
                log_id, status="reverted", operation_type="return_to_source",
                current_parent_id=restored[video.original_parent_id],
                current_name=video.original_name, error="",
            ):
                raise RuntimeError("送回后的业务状态未能持久化")
        except Exception as exc:
            if completed:
                try:
                    begin_return_compensation(log_id, operation_token, [item.step_id for item in completed])
                except Exception as persist_exc:
                    raise DirectoryScrapeConflictError(
                        "送回回执暂未保存，未启动无法记账的补偿；数据库恢复后将核对日志。"
                        "清理、STRM等后处理未执行，请勿重复操作"
                    ) from persist_exc
            self._rollback_transitions(completed)
            db.update_organize_log(
                log_id, status=self._failure_status(log_id, "failed"), error=str(exc)
            )
            raise
        post_warnings = self._run_post_actions(items=items, rules=rules, transitions=completed)
        empty_dirs_cleaned, directory_warnings = (
            self._cleanup_empty_directories(
                log_id=log_id,
                directories=cleanup_directories,
                protected=cleanup_protected,
                target_root_id=rules.target_dir_id,
            )
        )
        warnings = [*cleanup_warnings, *directory_warnings, *post_warnings]
        if not cleanup_directories:
            cleanup_status = "retained" if cleanup_warnings else "not_applicable"
        elif empty_dirs_cleaned >= len(cleanup_directories):
            cleanup_status = "cleaned"
        elif empty_dirs_cleaned > 0:
            cleanup_status = "partial"
        else:
            cleanup_status = "retained"
        return {
            "success": True, "log_id": log_id, "item_count": len(items),
            "empty_dirs_cleaned": empty_dirs_cleaned,
            "empty_dir_cleanup_status": cleanup_status,
            "warnings": list(dict.fromkeys(warnings)),
        }

    def preflight_revert(self, log_id: int) -> dict:
        """只读核对原前像、完整媒体组和全部回退目标，供确认卡及原执行链共用。"""
        detail = self.detail(log_id)
        if not detail["allowed_actions"]["revert"]:
            raise ValueError("没有可安全回退的上一版操作快照")
        steps = [dict(row) for row in organize_history_repo.list_latest_reversible_organize_steps(log_id)]
        if not steps:
            raise ValueError("没有可安全回退的操作步骤")
        snapshots = [str(step.get("state_before_json") or "") for step in steps if step.get("state_before_json")]
        if len(set(snapshots)) > 1:
            raise ValueError("最近操作包含不一致的业务前像，必须人工核验")
        try:
            snapshot = json.loads(snapshots[0]) if snapshots else None
        except (TypeError, ValueError) as exc:
            raise ValueError("最近操作的业务前像损坏，必须人工核验") from exc
        items = self._load_items(log_id)
        items_by_file = {item.file_id: item for item in items}
        if {str(step.get("file_id") or "") for step in steps} != set(items_by_file):
            raise ValueError("最近操作的媒体组步骤不完整，禁止只回退部分成员")
        targets: list[tuple[CorrectionItem, str, str]] = []
        for previous in steps:
            item = items_by_file.get(str(previous.get("file_id") or ""))
            if not item:
                raise RuntimeError("操作快照中的文件已不属于当前媒体组")
            targets.append((
                item, str(previous.get("from_parent_id") or ""),
                str(previous.get("from_name") or ""),
            ))
        self._preflight_restore_targets(targets)
        return {"detail": detail, "steps": steps, "snapshot": snapshot, "items": items, "targets": targets}

    def revert_latest(self, log_id: int, operation_token: str,
                      expected_version: int) -> dict:
        prepared = self.preflight_revert(log_id)
        steps, items, targets = (prepared[key] for key in ("steps", "items", "targets"))
        snapshot = prepared["snapshot"]
        legacy_warning = "" if snapshot is not None else "历史步骤缺少业务前像，本次仅回退文件位置和名称；原媒体身份需人工核验"
        items_by_file = {item.file_id: item for item in items}
        if not db.claim_organize_log_operation(
            log_id, operation_token, "reverting", tuple(REVERT_STATUSES), expected_version,
        ):
            raise RuntimeError("日志状态或版本已变化，请刷新后重试")
        completed: list[AppliedTransition] = []
        try:
            restored = self._restore_directory_targets(
                log_id, operation_token, [parent for _item, parent, _name in targets],
            )
            self._verify_targets_available(
                [(item, restored[parent], name) for item, parent, name in targets],
                allow_group_file_ids={item.file_id for item in items},
            )
            if snapshot is not None:
                for state in [snapshot['log'], *snapshot['items']]:
                    parent = state.get('target_parent_id')
                    if parent in restored:
                        state['target_parent_id'] = restored[parent]
            for index, previous in enumerate(reversed(steps), start=1):
                item = items_by_file[str(previous.get("file_id") or "")]
                target_parent = restored[str(previous.get("from_parent_id") or "")]
                target_name = str(previous.get("from_name") or "")
                step_id = organize_history_repo.add_organize_operation_step(
                    log_id, operation_token, index, "revert",
                    file_id=item.file_id, from_parent_id=item.current_parent_id,
                    from_name=item.current_name, to_parent_id=target_parent,
                    to_name=target_name, status="running",
                )
                try:
                    transition = self._apply_transition(
                        item, target_parent, target_name, step_id, rename_first=True,
                    )
                    completed.append(transition)
                    db.update_organize_log_item(
                        item.id, current_parent_id=target_parent,
                        current_name=target_name, status="success", error="",
                    )
                    organize_history_repo.finish_organize_operation_step(step_id, "success")
                except Exception as exc:
                    organize_history_repo.finish_organize_operation_step(step_id, "failed", str(exc))
                    raise
            refreshed_items = self._load_items(log_id)
            video = self._video(refreshed_items)
            finish_fields = {
                "status": "reverted", "operation_type": "revert",
                "current_parent_id": video.current_parent_id, "current_name": video.current_name,
                "error": legacy_warning,
            }
            if snapshot is not None:
                persisted = organize_history_repo.restore_organize_business_snapshot(log_id, snapshot, **finish_fields)
            else:
                # 同一执行器的历史降级：只承诺步骤中可证实的路径逆操作，不猜身份。
                persisted = db.update_organize_log(log_id, **finish_fields)
            if not persisted:
                raise RuntimeError("回退后的业务状态未能持久化")
        except Exception as exc:
            self._rollback_transitions(completed)
            db.update_organize_log(
                log_id, status=self._failure_status(log_id, "revert_failed"), error=str(exc)
            )
            raise
        rules = OrganizeRules.from_config()
        warnings = ([legacy_warning] if legacy_warning else []) + self._run_post_actions(
            items=refreshed_items, rules=rules, transitions=completed
        )
        return {
            "success": True, "log_id": log_id, "item_count": len(completed),
            "warnings": warnings,
        }

    def _capture_delete_cleanup(
        self, parent_ids: set[str], rules: OrganizeRules,
    ) -> tuple[list[GuangYaFile], set[str], dict[str, list[dict]], list[str]]:
        """删除前捕获直接父目录与所属下载根；子目录删空后不能再沿父链定位。"""
        from app.modules.download_staging_cleanup import source_inside_protected_staging
        from app.modules.organize_tasks import _protected_organize_root_ids
        from app.repositories.download_staging import list_staging_cleanup_requests

        protected, error = _protected_organize_root_ids(rules)
        if error:
            return [], protected, {}, ["来源根配置无法核验，已保留媒体父目录"]
        directories: list[GuangYaFile] = []
        staging_requests: dict[str, list[dict]] = {}
        warnings: list[str] = []
        try:
            requests = list_staging_cleanup_requests()
            info_cache: dict = {}
            for parent_id in sorted(parent_ids - {""}):
                owners = [row for row in requests if source_inside_protected_staging(
                    self.client, parent_id, {str(row["gy_target_dir"])}, info_cache=info_cache,
                )]
                if owners:
                    staging_requests[parent_id] = owners
        except Exception as exc:
            logger.warning("删除前定位下载暂存目录失败 type=%s", type(exc).__name__)
            # 归属未完整核验时不扩张清理范围，文件删除仍按原日志快照执行。
            return [], protected, {}, ["下载目录归属无法核验，已保留空目录，请稍后核对"]
        for directory_id in sorted(parent_ids - protected - {""}):
            try:
                directory = self.client.file_info(directory_id)
                if directory is None or not directory.is_dir or directory.file_id != directory_id:
                    raise ValueError("目录身份无法核验")
                directories.append(replace(directory))
            except Exception as exc:
                logger.warning("删除前核验媒体父目录失败 dir=%s type=%s", directory_id, type(exc).__name__)
                warnings.append(f"无法核验父目录 {directory_id}，已保留该目录")
        return directories, protected, staging_requests, warnings

    def _finish_delete_cleanup(
        self, *, log_id: int, directories: list[GuangYaFile], protected: set[str],
        directory_log_ids: dict[str, int], staging_requests: dict[str, list[dict]],
        failed_parents: set[str],
    ) -> tuple[int, list[str]]:
        """单条和批量删除共用收尾；普通目录只清父级，下载目录清到自有 MF 根。"""
        from app.modules.organize_tasks import OrganizeTaskManager

        cleaned, warnings = self._cleanup_empty_directories(
            log_id=log_id,
            directories=[item for item in directories if item.file_id in directory_log_ids],
            protected=protected, directory_log_ids=directory_log_ids,
            trigger="manual_delete_empty_dir_cleanup",
        )
        blocked = {int(row["id"]) for parent in failed_parents
                   for row in staging_requests.get(parent, [])}
        requests = {int(row["id"]): row for parent in directory_log_ids
                    for row in staging_requests.get(parent, []) if int(row["id"]) not in blocked}
        # 这是用户明确选择“媒体及空目录”的删除，不受自动整理 clean_empty 开关影响。
        rules = replace(OrganizeRules.from_config(), clean_empty=True)
        for request_id, row in requests.items():
            try:
                report = OrganizeTaskManager._cleanup_download_staging(
                    self.client, [request_id],
                    [{"id": str(row["gy_target_dir"]), "name": str(row["gy_staging_name"])}],
                    rules=rules, expected_identities={request_id: row}, allow_running=False,
                )
                cleaned += int(report.get("cleaned") or 0)
                warnings.extend(f"下载 #{request_id}：{reason}" for reason in report.get("reasons", []))
            except Exception as exc:
                logger.warning("回收媒体后下载目录收尾失败 request=%s type=%s", request_id, type(exc).__name__)
                warnings.append(f"下载 #{request_id}：媒体已回收，暂存目录清理未完成，请核对")
        return cleaned, warnings

    def _prepare_delete_group(
        self, log_id: int, operation_token: str, confirm_text: str, *, retained: GuangYaFile | None = None,
    ) -> list[CorrectionItem]:
        detail = self.detail(log_id)
        if retained is None and confirm_text != "DELETE":
            raise ValueError("请输入 DELETE 确认移入光鸭回收站")
        if not detail["allowed_actions"]["delete"] or detail["delete_verification_pending"]:
            raise ValueError(detail.get("safety_notice") or "当前状态不能删除")
        recycled = {item["id"] for item in detail["items"] if item["status"] == "deleted"}
        if recycled and (
            retained is not None or not recycled <= organize_history_repo.confirmed_recycled_organize_item_ids(log_id)
        ):
            raise DirectoryScrapeConflictError("媒体组存在缺少原回收证据的成员，请核对后刷新日志")
        if organize_history_repo.has_organize_recycle_operation(log_id, operation_token):
            raise DirectoryScrapeConflictError("请刷新日志并确认新的回收操作")
        items = [self._to_item(item) for item in detail["items"] if item["id"] not in recycled]
        if not items:
            raise ValueError("媒体组已回收，没有可再次提交的成员")
        ordered = sorted(items, key=lambda item: item.role == "video")
        try:
            if retained is not None and any(item.file_id == retained.file_id for item in ordered):
                raise DirectoryScrapeConflictError("保留归档文件不能同时作为回收来源")
            if retained is not None and organize_history_repo.has_unresolved_delete_audits(
                [item.file_id for item in ordered],
            ):
                raise DirectoryScrapeConflictError("来源文件存在结果未知的回收审计，已停止自动重复回收，请先核对云盘")
            self._preflight_delete_items(ordered)
        except Exception as exc:
            for item in ordered:
                record_blocked_delete(
                    trigger="duplicate_cleanup" if retained is not None else "manual",
                    reason=f"{_DUPLICATE_DELETE_REASON}；{exc}" if retained is not None else str(exc),
                    candidate=DeleteCandidate(
                        item.file_id, item.current_name, item.current_parent_id,
                        item.size, item.etag,
                    ),
                    replacement=DeleteCandidate(
                        retained.file_id, retained.name, retained.parent_id,
                        retained.size, retained.etag,
                    ) if retained is not None else None,
                    organize_log_id=log_id,
                )
            if retained is not None:
                failure = DirectoryScrapeConflictError(str(exc))
                setattr(failure, "provider_write_not_started", True)
                raise failure from exc
            raise
        return ordered

    def _execute_claimed_delete(
        self, log_id: int, operation_token: str,
        ordered: list[CorrectionItem], *, deleted_in_batch: set[str] | None = None,
        retained: GuangYaFile | None = None,
        before_delete: Callable[[], None] | None = None,
        admit_delete: Callable[[], None] | None = None,
    ) -> dict:
        deleted: set[str] = set()
        batch_deleted = deleted_in_batch if deleted_in_batch is not None else set()
        confirmed_steps: list[int] = []
        error: Exception | None = None
        try:
            for index, item in enumerate(ordered, start=1):
                step_id = organize_history_repo.add_organize_operation_step(
                    log_id, operation_token, index, "delete",
                    file_id=item.file_id, from_parent_id=item.current_parent_id,
                    from_name=item.current_name, status="running",
                )
                provider_confirmed = False
                try:
                    if item.file_id not in batch_deleted:
                        def delete_current(current=item):
                            try:
                                if before_delete is not None:
                                    before_delete()
                                self._preflight_delete_items([current])
                                if admit_delete is not None:
                                    admit_delete()
                            except Exception as exc:
                                setattr(exc, "provider_write_not_started", True)
                                raise
                            result = self.client.delete([current.file_id])
                            if result is False:
                                raise RuntimeError("云盘未确认文件回收结果")
                            return result

                        execute_recycle_bin_delete(
                            self.client,
                            trigger="duplicate_cleanup" if retained is not None else "manual",
                            reason=(
                                _DUPLICATE_DELETE_REASON if retained is not None
                                else "用户在整理日志中输入 DELETE 显式确认"
                            ),
                            candidate=DeleteCandidate(
                                item.file_id, item.current_name, item.current_parent_id,
                                item.size, item.etag,
                            ),
                            replacement=DeleteCandidate(
                                retained.file_id, retained.name, retained.parent_id,
                                retained.size, retained.etag,
                            ) if retained is not None else None,
                            organize_log_id=log_id,
                            delete_operation=delete_current,
                            on_intent=lambda audit_id, generation: organize_history_repo.bind_organize_recycle_intent(
                                step_id, audit_id, generation,
                            ),
                        )
                        provider_confirmed = True
                        deleted.add(item.file_id)
                        batch_deleted.add(item.file_id)
                    if not db.update_organize_log_item(item.id, status="deleted", error=""):
                        raise RuntimeError("删除成员回执未保存")
                    if not organize_history_repo.finish_organize_operation_step(step_id, "success"):
                        raise RuntimeError("删除步骤回执未保存")
                    if provider_confirmed:
                        confirmed_steps.append(step_id)
                except Exception as exc:
                    failure = exc
                    if provider_confirmed:
                        failure = OrganizeWriteOutcomeUnknown(
                            f"光鸭已确认回收，本地步骤待核验：{redact_sensitive_text(exc)}"
                        )
                    unknown = isinstance(failure, OrganizeWriteOutcomeUnknown)
                    try:
                        organize_history_repo.finish_organize_operation_step(
                            step_id, "interrupted" if unknown else "failed", str(failure),
                        )
                    except Exception as persist_error:
                        if not unknown:
                            raise
                        logger.warning("保存待核验回收步骤失败 log=%s type=%s", log_id, type(persist_error).__name__)
                    if failure is exc:
                        raise
                    raise failure from exc
        except Exception as exc:
            error = exc
        warnings: list[str] = []
        if deleted:
            try:
                warnings = self._cleanup_recycled_strm(deleted)
            except Exception as exc:
                logger.warning("日志删除后 STRM 收尾失败 log=%s type=%s", log_id, type(exc).__name__)
                warnings.append("云端文件已移入回收站，但 STRM 本地收尾未完成，请核对后同步")
        unknown = isinstance(error, OrganizeWriteOutcomeUnknown)
        message = "；".join([str(error), *warnings] if error is not None else warnings)
        status = "deleted"
        if error is not None:
            partial = deleted or unknown or any(
                item["status"] == "deleted" for item in db.list_organize_log_items(log_id)
            )
            status = "partial_failed" if partial else "failed"
        elif retained is not None:
            message = "；".join([f"{_DUPLICATE_DELETE_REASON}（已回收）", *warnings])
        log_fields = {"status": status, "error": message}
        if status != "failed":
            log_fields["operation_type"] = "delete"
        try:
            if not db.update_organize_log(log_id, **log_fields):
                raise RuntimeError("整理日志终态未保存")
            if not warnings:
                organize_history_repo.acknowledge_organize_recycle_cleanup(confirmed_steps)
        except Exception as exc:
            if not deleted and not unknown:
                raise
            raise OrganizeWriteOutcomeUnknown("光鸭回收的本地回执待核验，请勿重复提交") from exc
        if error is not None:
            if unknown:
                raise OrganizeWriteOutcomeUnknown(message) from error
            provider_not_called = bool(getattr(error, "provider_write_not_started", False))
            failure = DirectoryScrapeConflictError(message) if retained is not None and provider_not_called else RuntimeError(message)
            if provider_not_called:
                setattr(failure, "provider_write_not_started", True)
            raise failure from error
        return {
            "success": True, "log_id": log_id, "deleted": len(deleted),
            "warnings": warnings,
        }

    @staticmethod
    def _cleanup_recycled_strm(deleted: set[str]) -> list[str]:
        rules = OrganizeRules.from_config()
        if not rules.link_strm:
            return []
        cleanup = cleanup_deleted_cloud_files(deleted, refresh_enabled=rules.emby_refresh)
        return list(cleanup.get("error_samples") or [])

    def reconcile_recycle(self, row) -> dict:
        """仅回读原操作与文件，确认后沿用 STRM 与媒体库的幂等收尾。"""
        if row["item_id"] is None:
            raise OrganizeWriteOutcomeUnknown("原媒体组成员已变化，请手动核对原回收操作及 STRM")
        candidate = DeleteCandidate(row["file_id"], row["file_name"], row["parent_id"], row["size"], row["gcid"])
        confirmed = row["step_status"] == "success"
        outcome = read_recycle_outcome(self.client, candidate, row["credential_generation"], confirmed=confirmed)
        if outcome == "unknown":
            if confirmed:
                raise OrganizeWriteOutcomeUnknown("已保存原回收回执，但当前云端文件状态无法安全核对，保留 STRM")
            raise OrganizeWriteOutcomeUnknown("尚无法核实原文件的回收结果，请核对云盘和回收站，勿重复提交")
        restored = outcome == "restored"
        if not restored:
            try:
                warnings = self._cleanup_recycled_strm({candidate.file_id})
            except Exception as exc:
                raise OrganizeWriteOutcomeUnknown("已核实云端回收，STRM 收尾待核对，可以再次核验原操作") from exc
            if warnings:
                raise OrganizeWriteOutcomeUnknown("已核实云端回收，STRM 收尾待核对：" + "；".join(warnings))
        complete, notice = organize_history_repo.settle_organize_recycle_verification(row, restored=restored)
        return {
            "success": True, "partial": not complete, "log_id": row["log_id"], "deleted": int(not restored),
            **({"restored": 1} if restored else {}),
            "warnings": [notice] if notice else [],
        }

    def delete_group(self, log_id: int, operation_token: str,
                     expected_version: int, confirm_text: str, *,
                     retained: GuangYaFile | None = None,
                     before_delete: Callable[[], None] | None = None,
                     admit_delete: Callable[[], None] | None = None) -> dict:
        """共用回收内核；自动回收由调用方 guard 授权，目录交原整理生命周期收尾。"""
        if retained is not None and before_delete is None:
            raise ValueError("自动回收必须提供删除前归档保留校验")
        pending = organize_history_repo.pending_organize_recycle_verifications(log_id=log_id, limit=1)
        if pending:
            if retained is not None or confirm_text != "DELETE":
                raise OrganizeWriteOutcomeUnknown("已有原回收操作待核对，请打开对应整理日志")
            row = pending[0]
            if expected_version != row["version"] and operation_token != row["operation_token"]:
                raise DirectoryScrapeConflictError("原整理日志已变化，请刷新后核对回收记录")
            return self.reconcile_recycle(row)
        ordered = self._prepare_delete_group(log_id, operation_token, confirm_text, retained=retained)
        directories, protected, staging_requests, warnings = (
            self._capture_delete_cleanup(
                {item.current_parent_id for item in ordered}, OrganizeRules.from_config(),
            )
            if retained is None else ([], set(), {}, [])
        )
        allowed = DELETE_STATUSES if retained is not None else MANUAL_DELETE_STATUSES
        if not db.claim_organize_log_operation(log_id, operation_token, "deleting", tuple(allowed), expected_version):
            raise RuntimeError("日志状态或版本已变化，请刷新后重试")
        result = self._execute_claimed_delete(
            log_id, operation_token, ordered, retained=retained, before_delete=before_delete,
            admit_delete=admit_delete,
        )
        if retained is not None:
            result["empty_dirs_cleaned"] = 0
            return result
        cleaned, directory_warnings = self._finish_delete_cleanup(
            log_id=log_id, directories=directories, protected=protected,
            directory_log_ids={item.current_parent_id: log_id for item in ordered},
            staging_requests=staging_requests, failed_parents=set(),
        )
        result["empty_dirs_cleaned"] = cleaned
        result["warnings"].extend([*warnings, *directory_warnings])
        if warnings or directory_warnings:
            db.update_organize_log(log_id, error="；".join(result["warnings"]))
        return result


def recover_organize_recycle_verification(after_step_id: int) -> int | None:
    """启动后沿原流水账做一次有界回读。调用方持有光鸭写入锁。"""
    rows = organize_history_repo.pending_organize_recycle_verifications(after_step_id=after_step_id, limit=1)
    if not rows:
        return None
    row = rows[0]
    service = OrganizeCorrectionService()
    try:
        if service.client.logged_in:
            service.reconcile_recycle(row)
    except OrganizeWriteOutcomeUnknown:
        # 证据尚不可用时保留原步骤，后续可从日志单独核对。
        pass
    except Exception as exc:
        # 单组无法结算时保留待核验回执，继续处理后面的组。
        logger.warning("回收回执待恢复 log=%s type=%s", row["log_id"], type(exc).__name__)
    finally:
        service.close()
    return int(row["step_id"])
