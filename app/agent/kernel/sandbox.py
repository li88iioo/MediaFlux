"""会话工作区：正常 Python/Shell，业务调用直达 SDK，隔离由操作系统执行。"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app import sdk
from app.agent.errors import ToolPipelineError, ToolRateLimitError, _ConfirmationPermitRejected, _ReadPermitRejected
from app.agent.public_safety import (
    public_tool_label,
    sanitize_public_text,
    sanitize_untrusted_filename,
)
from app.agent.public_view import public_result_state
from app.indexers.ranking import TECHNICAL_FILTER_CHOICES
from app.modules.agent_files import workspace_path
from app.modules.media_library import MediaLibraryError
from app.modules.process_lock import CrossProcessLock
from app.runtime_paths import get_runtime_paths
from app.sdk import METHODS, call_owner, describe_methods, describe_namespaces
from app.sensitive_data import redact_sensitive_text

from . import tool_calls
from .capabilities import KernelToolSpec, ToolEffect
from .projection import ToolOutcome, _json_safe
from .state_types import SessionBusyError, _PublicationUnprotected
from .task_state import identity, observation_patch, read_observations
from .tool_calls import PipelineResult, SDKReadRetry
from .ux_display import display_text

if TYPE_CHECKING:
    from .effects import EffectExecutor
    from .pipeline import ToolPipeline
    from .tool_calls import ToolCallContext

_TASK_METHODS = frozenset({"task", "start_task", "revise_task", "checkpoint_task", "cancel_task", "task_stage", "remember_material"})
_CHILD = Path(__file__).with_name("sandbox_child.py")
_CLIENT = Path(__file__).with_name("workspace_client.py")
_SKILLS = Path(__file__).parent.parent / "skills"
_OUTPUT_CHARS = 16_000
_REQUEST_BYTES = 4 * 1024 * 1024
_WORKSPACE_BYTES = 256 << 20
_WORKSPACE_ENTRIES = 4096
_STORAGE_CHECK_SECONDS = 0.5
_SCOPED_READS = {"library.episodes", "library.audit", "library.updates", "resources.search", "cloud.search_files", "playback.failures", "strm.failures", "strm.status"}
_SCOPE_UNKNOWN = "查询范围未确认"
_SITE_ID = re.compile(r"[a-z0-9_-]{1,32}")
_SCOPE_SITE_LIMIT = 12


def _resource_scope(result: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    request = result.get("request")
    attempted, succeeded = result.get("sites_attempted"), result.get("sites_succeeded")
    if (not isinstance(request, dict) or not {"year", "sites"} <= request.keys()
            or not isinstance(attempted, list) or not isinstance(succeeded, list)):
        return None, _SCOPE_UNKNOWN
    year = request["year"]
    if year is not None and (type(year) is not int or not 1800 <= year <= 2200):
        return None, _SCOPE_UNKNOWN
    default = request["sites"] is None
    # 站点以索引器回执为准。该列表已通过注册表选站，允许公开的扩展站点 ID。
    sites = list(dict.fromkeys(site for site in attempted if isinstance(site, str) and _SITE_ID.fullmatch(site)))[:_SCOPE_SITE_LIMIT]
    returned = [site for site in sites if site in succeeded]
    scope: dict[str, Any] = {"year": year, "site_scope": "default" if default else "selected",
                             "sites_attempted": sites, "sites_succeeded": returned}
    parts = [f"年份条件 {year}" if year is not None else "未指定年份"]
    if default:
        parts.append("未指定站点（默认范围）")

    technical = result.get("technical_filter")
    if isinstance(technical, dict) and isinstance(requested := technical.get("requested"), dict):
        filters = {key: value for key, choices in TECHNICAL_FILTER_CHOICES.items()
                   if (value := requested.get(key)) and type(value) is type(choices[0]) and value in choices}
        if filters:
            filter_scope: dict[str, Any] = {"requested": filters}
            if technical.get("basis") == "release_title_only":
                filter_scope["basis"] = "release_title_only"
            if technical.get("stream_verified") is False:
                filter_scope["stream_verified"] = False
            scope["technical_filter"] = filter_scope
            labels = ["排除已标 HDR" if key == "exclude_hdr" else str(value) for key, value in filters.items()]
            if filter_scope.get("basis") == "release_title_only" and filter_scope.get("stream_verified") is False:
                labels.append("按发布名筛选，未核验文件")
            parts.append("规格筛选条件 " + "、".join(labels))

    if len(sites) < len(attempted):
        scope["sites_limited"] = True
        parts.append("站点列表仅展示部分")
    if sites:
        parts.append("站点范围 " + "、".join(sites))
    if missing := [site for site in sites if site not in returned]:
        parts.append("未取得结果 " + "、".join(missing))
    return scope, " · ".join(parts)


def _annotate_sdk_scope(call: dict[str, Any], arguments: dict[str, Any], result: dict[str, Any] | None = None) -> str:
    """同一份宿主投影供短回执和处理过程使用，范围不代表读取成功。"""
    method = call["method"]
    download_timeline = method == "activity.timeline" and arguments.get("kind") == "download"
    if method not in _SCOPED_READS and not download_timeline:
        return ""
    call["scope"] = None
    if result is None or result.get("status") == "cancelled":
        return "查询未执行" if call.get("execution_started") is False else _SCOPE_UNKNOWN
    if method == "resources.search":
        call["scope"], summary = _resource_scope(result)
        return summary
    if method == "cloud.search_files":
        if (type(result.get("page")) is not int or not isinstance(result.get("items"), list)
                or type(result.get("has_more")) is not bool):
            return _SCOPE_UNKNOWN
        call["scope"] = {"basis": "file_name_index", "inventory_complete": False,
                         "page": result["page"], "has_more": result["has_more"]}
        return "仅核对文件名关键词；未命中时，其他命名的文件仍未知"

    data = result.get("data")
    if not isinstance(data, dict):
        return _SCOPE_UNKNOWN
    if download_timeline:
        stages = data.get("stages")
        if data.get("kind") != "download" or not isinstance(stages, list):
            return _SCOPE_UNKNOWN
        scope: dict[str, Any] = {"request_id": arguments["identifier"]}
        for item in stages:
            key = {"STRM": "strm_run_id", "光鸭整理": "organize_run_id"}.get(item.get("stage"))
            run_id = item.get("run_id")
            if key and type(run_id) is int and run_id > 0:
                scope[key] = run_id
        call["scope"] = scope
        return f"本单关联 STRM 运行 #{scope['strm_run_id']}" if "strm_run_id" in scope else "此单无关联 STRM 运行编号"
    if method == "strm.status":
        if arguments.get("run_id") is None and "last_run" in data:
            call["scope"] = {"basis": "scheduler_snapshot"}
            return "调度器当前快照，仅摘要最近运行；不能据此统计运行次数或归属"
        if isinstance(task := data.get("task"), dict) and type(run_id := task.get("run_id")) is int:
            call["scope"] = {"basis": "bound_run", "run_id": run_id}
            return f"指定 STRM 运行 #{run_id}"
        return _SCOPE_UNKNOWN
    if method == "strm.failures":
        filters = data.get("filters")
        if data.get("status_scope") != "filtered" or not isinstance(filters, dict):
            return _SCOPE_UNKNOWN
        source_id = filters.get("source_id")
        action, status = filters.get("action"), filters.get("status")
        if not isinstance(source_id, str) or action not in {"", "generate", "metadata"} or status not in {"all", "open", "retrying", "resolved"}:
            return _SCOPE_UNKNOWN
        source = display_text(source_id, limit=80)
        call["scope"] = {"source_id": source, "action": action, "status": status}
        label = f"来源 {source}" if source else "全部来源" if not source_id else "指定来源"
        return f"{label} · {action or '全部动作'} · {status}"
    if method == "playback.failures":
        hours, instance = data.get("window_hours"), data.get("instance_id")
        if type(hours) is not int or "instance_id" not in data or (instance is not None and type(instance) is not int):
            return _SCOPE_UNKNOWN
        call["scope"] = {"instance_id": instance, "window_hours": hours}
        subject = "全部反代实例" if instance is None else f"反代实例 #{instance}"
        return f"{subject} · 最近 {hours} 小时的已记录请求"
    if method == "library.episodes" and arguments.get("series_id"):
        server = data.get("server")
        if not data.get("series_id") or server not in ("jellyfin", "emby"):
            return _SCOPE_UNKNOWN
        scope = {"library_scope": "series", "server": server}
        parts = [f"指定剧集库存（{'Jellyfin' if server == 'jellyfin' else 'Emby'}）"]
    elif method == "library.updates" or data.get("library_name") == "":
        scope = {"library_scope": "all_configured"}
        parts = ["未指定库（全库范围）"]
    elif arguments.get("library_name") and isinstance(name := data.get("library_name"), str):
        safe_name = name if display_text(name, limit=80) == name else None
        scope = {"library_scope": "named", "library_name": safe_name}
        parts = [f"库名条件「{safe_name}」" if safe_name else "已指定库（名称不公开）"]
    else:
        return _SCOPE_UNKNOWN
    if method == "library.updates" and isinstance(items := data.get("items"), list):
        scope["batch_size"] = len(items)
        parts.append(f"批量 {len(items)} 项")
    cutoff = data.get("as_of")
    if method == "library.episodes" or (method == "library.updates" and arguments.get("media_type") == "movie"):
        scope.update(as_of=None, as_of_source="not_applicable")
        parts.append("无播出截止日")
    elif isinstance(cutoff, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", cutoff):
        default = arguments.get("as_of") is None
        scope.update(as_of=cutoff, as_of_source="default" if default else "specified")
        parts.append(f"截止日未指定（默认 {cutoff}）" if default else f"截止日 {cutoff}")
    else:
        scope.update(as_of=None, as_of_source="unknown")
        parts.append("截止日未确认")
    call["scope"] = scope
    return " · ".join(parts)


def _activity_subject(method, arguments, result):
    if method == "activity.timeline":
        kind = arguments.get("kind")
        label = {"download": "下载请求", "organize": "整理记录", "local_media": "本地任务"}.get(kind) if isinstance(kind, str) else None
        number = arguments.get("identifier")
        return f"{label} #{number}" if label and type(number) is int and number > 0 else ""
    if method == "cloud.info":
        if "item" in result and result["item"] is None:
            return "未找到该文件或目录"
        item = result.get("item")
        return sanitize_untrusted_filename(item["name"]) if isinstance(item, dict) and isinstance(item.get("name"), str) else ""
    if method != "cloud.list":
        return next((arguments[key] for key in ("query", "title", "keyword")
                     if isinstance(arguments.get(key), str) and arguments[key].strip()), "")
    root, parent_id = result.get("root"), result.get("parent_id")
    path = root.get("path") if isinstance(root, dict) else None
    if path == "/" or parent_id == "0":
        return "根目录"
    if isinstance(path, str) and path.startswith("/"):
        path = sanitize_untrusted_filename(path, limit=len(path))
        if directory := sanitize_public_text(path.strip("/").replace("/", " › "), limit=160):
            return directory
    return f"目录 ID {parent_id}" if isinstance(parent_id, str) and parent_id.isdecimal() else ""


def _sdk_activity(identity, method, arguments, *, status="running", result=None, error="", scope_summary=""):
    if method.startswith(("session.", "skills.")):
        return None
    result = result if isinstance(result, dict) else {}
    subject = _activity_subject(method, arguments, result)
    parts = [subject] if subject else []
    if error:
        parts.append(error)
    elif result:
        data = result["data"] if isinstance(result.get("data"), dict) else result
        summary = None if method == "cloud.list" else result.get("summary") or result.get("message")
        if isinstance(summary, str) and summary:
            parts.append(summary)
        elif isinstance(items := data.get("items"), list):
            parts.append(f"本次返回 {len(items)} 项")
        elif isinstance(episodes := data.get("episodes"), list):
            season = data.get("season_number")
            parts.append((f"第 {season} 季：" if type(season) is int else "")
                         + f"本次返回 {len(episodes)} 条集目信息")
        elif isinstance(item := data.get("item"), dict):
            parts.append(str(item.get("title") or item.get("name") or "已取得作品详情"))
        for key, label in (("video_count", "视频"), ("regular_count", "正片")):
            if type(count := data.get(key)) is int and count >= 0:
                parts.append(f"{label} {count} 个")
        if result.get("partial") is True or data.get("partial") is True:
            parts.append("结果不完整")
        if result.get("truncated") is True or data.get("truncated") is True:
            parts.append("结果已截断")
        if result.get("has_more") is True or data.get("has_more") is True:
            parts.append("还有后续页")
    if scope_summary:
        parts = [scope_summary, *(safe for part in parts if (safe := sanitize_public_text(part, limit=300)))]
    separator = " · " if scope_summary or method == "cloud.list" else "；"
    return {"id": identity, "kind": "tool", "method": method,
            "label": public_tool_label(method), "status": status,
            "summary": sanitize_public_text(separator.join(parts), limit=300)}


@lru_cache(maxsize=1)
def _workspace_probe() -> str:
    """固定无业务命令验证实际系统权限，不把已安装依赖误当可执行；进程内只探测一次。"""
    try:
        result = subprocess.run([sys.executable, "-I", "-S", "-B", str(_CHILD), "--check"],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"无法启动代码工作区隔离：{exc}"
    if result.returncode:
        guidance = "请检查系统用户命名空间及沙箱权限。"
        if os.environ.get("MEDIAFLUX_CONTAINER") == "1":
            guidance = (
                "Docker 部署请核对 MediaFlux 服务的 security_opt 包含 "
                "seccomp=unconfined 和 apparmor=unconfined，然后重新创建容器；"
                "仅重启旧容器不会更新权限。若已配置仍失败，请检查宿主机用户命名空间支持。"
            )
        return "代码工作区隔离不可用。" + guidance + "原始错误：" + result.stderr.strip()[:600]
    return ""


def workspace_unavailable_reason() -> str:
    if sys.platform != "linux":
        return "代码工作区当前需要 Linux 系统隔离支持"
    if shutil.which("bwrap") is None:
        return "缺少 bubblewrap；请安装系统包 bubblewrap 和 libseccomp2"
    return _workspace_probe()


def sandbox_supported() -> bool:
    return not workspace_unavailable_reason()


def _adopt_legacy_work(directory: int) -> None:
    """仅升级旧 root 工作区时接回历史工作文件，不跟随软链接或接管外部硬链接。"""
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                nested = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    _adopt_legacy_work(nested)
                finally:
                    os.close(nested)
            elif info.st_uid != os.geteuid():
                if info.st_nlink > 1:
                    raise ValueError("cannot adopt a hard-linked workspace file")
                os.chown(entry.name, os.geteuid(), os.getegid(), dir_fd=directory, follow_symlinks=False)
    os.fchown(directory, os.geteuid(), os.getegid())


def _workspace_storage_issue(root: Path) -> str | None:
    """累计会话文件和在途 SDK 文件。目录遍历锚定文件描述符，不跟随软链接。"""
    total = entries = 0

    def scan_error(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    for name in ("work", "output", "run"):
        directory = root / name
        if not directory.exists():
            continue
        for _, dirs, files, fd in os.fwalk(directory, onerror=scan_error):
            entries += len(dirs) + len(files)
            if entries > _WORKSPACE_ENTRIES:
                return f"本会话工作文件及输出超过 {_WORKSPACE_ENTRIES} 项；请新建会话，原文件仍保留。"
            for filename in files:
                try:
                    info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue  # 客户端已读走响应，或文件在扫描期间改名。
                if stat.S_ISREG(info.st_mode):
                    total += max(info.st_size, info.st_blocks * 512)
                    if total > _WORKSPACE_BYTES:
                        return f"本会话工作文件及输出超过 {_WORKSPACE_BYTES >> 20} MiB；请新建会话，原文件仍保留。"
    return None


def _prepare_workspace(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    # 旧版工作区迁移保留工作文件、输出和会话输入。
    if (root / ".version").exists():
        directory = os.open(root / "work", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _adopt_legacy_work(directory)
        finally:
            os.close(directory)
        for entry in root.iterdir():
            if entry.name in {"work", "output", "media-inputs"}:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    for directory in ("work", "output", "run", "opt/mf"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    # 协议文件不回放；上一轮 worker 已全部退出，只有宿主可以更新运行文件。
    for entry in (root / "run").iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if issue := _workspace_storage_issue(root):
        raise ToolPipelineError(issue, code="workspace_storage_limit")
    content = {"mf.py": _CLIENT.read_text(encoding="utf-8"),
               "mf-methods.json": json.dumps(describe_methods(), ensure_ascii=False),
               "cli": '#!/bin/sh\nexec /usr/local/bin/python -m mf "$@"\n'}
    for name, value in content.items():
        path = root / "opt/mf" / name
        path.unlink(missing_ok=True)
        path.write_text(value, encoding="utf-8")
        path.chmod(0o555 if name == "cli" else 0o444)


class _SDKRequests:
    def __init__(self, context: ToolCallContext, root: Path, effects: EffectExecutor):
        from app.agent.kernel.ports.resource_presentation import ResourcePresentation

        self.context = context
        self.root = root
        self.calls: list[dict[str, Any]] = []
        self.completed_responses: list[tuple[str, dict[str, Any]]] = []
        self.patches = []
        self.pending: dict[str, asyncio.Task] = {}
        self.accepted: set[str] = set()
        self.effects = effects
        from .session_service import SessionService
        self.session_service = SessionService(effects, context)
        self.presentation = ResourcePresentation(context, effects, self.session_service.snapshots)
        self.proposal: PipelineResult | None = None
        self.proposal_request = ""
        self.stop_ready = asyncio.Event()
        self.quota_stop_request: str | None = None
        self.read_retry: SDKReadRetry | None = None
        self.refused_reads: dict[str, str] = {}
        self.settled_confirmations: list[str] = []
        self.effect_lock = asyncio.Lock()
        self.advancing = False
        self.running_requests = 0
        self.material_write_generation = 0
        self.uid = None
        for name, mode in (("mf-requests", 0o700), ("mf-responses", 0o755)):
            directory = root / "run" / name
            directory.mkdir(mode=mode)
            directory.chmod(mode)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        self.requests_fd = os.open(root / "run/mf-requests", flags)
        self.responses_fd = os.open(root / "run/mf-responses", flags)

    @property
    def stopping(self):
        return self.proposal is not None or self.quota_stop_request is not None

    def read(self, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=self.requests_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != self.uid or info.st_size > _REQUEST_BYTES):
                raise ValueError("无效的 SDK 请求文件，须为不超过 4 MiB 的独立普通文件")
            data = stream.read(_REQUEST_BYTES + 1)
        if len(data) > _REQUEST_BYTES:
            raise ValueError("SDK 请求超过 4 MiB")
        return json.loads(data)

    def write(self, name, data):
        temporary = "." + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self.responses_fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), 0o444)
            os.replace(temporary, name, src_dir_fd=self.responses_fd, dst_dir_fd=self.responses_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.responses_fd)
            except FileNotFoundError:
                pass

    def check_publication(self, conn):
        """内部经验落库与原会话发布权在同一事务内校验。"""
        from .persistence import SQLiteKernelStore

        self.context.cancellation.raise_if_cancelled()
        store = self.effects.state_store
        if not isinstance(store, SQLiteKernelStore):
            raise RuntimeError("长期技能保存需要持久会话仓储")
        store.require_current_in_transaction(self.context.lease, conn)

    def task_observations(self):
        pending, self.patches = self.patches, []
        return replace(pending[0], payload={"observations": {
            key: fact for patch in pending for key, fact in patch.payload["observations"].items()
        }}) if pending else None

    def sync_deadline(self):
        if self.context.read_execution is not None:
            deadline, error = self.context.read_execution
            if deadline.expired():
                raise error
            deadline.reschedule((self.context.continuation_policy or {}).get("deadline"))

    async def flush_task_observations(self):
        patch = self.task_observations()
        if patch is not None:
            await self.apply_task_patch(patch)

    async def apply_task_patch(self, patch):
        if self.context.task_control is None:
            raise ToolPipelineError("当前执行未绑定持久任务运行时", code="task_runtime_unavailable")
        task = await self.context.task_control(patch)
        self.context = replace(self.context, current_task=task)
        self.session_service.context = self.context

    async def refresh_task_context(self):
        if self.context.task_control is not None:
            task = await self.context.task_control(None)
            self.context = replace(self.context, current_task=task)
            self.session_service.context = self.context

    async def session_call(self, method, arguments):
        if method in _TASK_METHODS:
            await self.flush_task_observations()
        result = await getattr(self.session_service, method)(**arguments)
        self.context = self.session_service.context
        self.sync_deadline()
        return result

    async def admit_read(self, name, method, arguments, normalized):
        # 只串行化准入。配额拒绝、确认和写入共用停止边界，已准入的读取仍可并行。
        async with self.effect_lock:
            if self.stopping:
                return False
            try:
                await self.effects.admit_call(method, normalized, self.context, effect=ToolEffect.READ)
            except _ReadPermitRejected as exc:
                if exc.rate_limit.get("reason") != "quota":
                    raise
                self.context.cancellation.raise_if_cancelled()
                parallel = any(other != name and task is not asyncio.current_task() and not task.done()
                               for other, task in self.pending.items())
                can_resume = (self.context.current_task is not None and self.context.continuation_binding is not None
                              and (not self.context.read_only or self.context.lease.continuation_id))
                # 持久任务的首次并发拒绝可交给脚本，让它收取其它在途回执。
                if can_resume and parallel and not self.refused_reads:
                    raise
                self.quota_stop_request = name
                if can_resume and not parallel:
                    invocation = {"v": 1, "method": method,
                                  "arguments": json.loads(json.dumps(normalized, allow_nan=False)), "rpc_id": name}
                    try:
                        tool_calls.resumed_sdk_read_arguments(invocation)
                    except ValueError:
                        pass  # 无法无损保存的读取仍停止脚本，跳过自动续行。
                    else:
                        self.read_retry = SDKReadRetry(exc, invocation, tuple(self.settled_confirmations))
                call = {"method": method, "ok": False, "status": exc.code,
                        "execution_started": False, "rate_limit": dict(exc.rate_limit)}
                scope_summary = _annotate_sdk_scope(call, normalized)
                self.calls.append(call)
                activity = _sdk_activity(name, method, arguments, status="failed", error="已达读取额度",
                                         scope_summary=scope_summary)
                try:
                    if activity:
                        await self.context.report_progress({"activity": activity})
                finally:
                    self.stop_ready.set()
                return False
        return True

    async def dispatch(self, name):
        self.running_requests += 1
        try:
            await self._dispatch(name)
        finally:
            self.running_requests -= 1

    async def dispatch_task_read(self, method, arguments):
        if not self.advancing or sdk.METHOD_EFFECTS.get(method) != "read" or method.startswith("session."):
            raise ToolPipelineError("自动补查只能执行已选业务读取", code="read_scope_required")
        name = uuid.uuid4().hex + ".json"
        self.accepted.add(name)
        return await self._dispatch(name, task_read={"method": method, "arguments": arguments})

    async def _dispatch(self, name, *, task_read=None):
        if self.stopping:
            return
        method = ""
        arguments = {}
        read_result = None
        budget_error = None
        activity = None
        current_task = self.context.current_task
        material_write_generation = self.material_write_generation
        observation: dict[str, Any] = {}
        checkpoint: dict[str, Any] | None = None
        read_key = ""
        read_started = ""
        prior_refusal = None
        stopped = threading.Event()
        loop = asyncio.get_running_loop()

        def session_call(method, arguments):
            return asyncio.run_coroutine_threadsafe(self.session_call(method, arguments), loop).result()

        def cancelled():
            return stopped.is_set() or self.context.cancellation.cancelled

        def remember(result):
            nonlocal checkpoint
            snapshot = {**observation, "completed_at": datetime.now(timezone.utc).isoformat(),
                        "partial": True, "result": result}
            if not cancelled():
                checkpoint = snapshot

        try:
            request = self.read(name) if task_read is None else task_read
            method = request["method"]
            if self.advancing and task_read is None:
                raise ToolPipelineError("正在推进只读任务，请等待当前批次结束", code="task_busy")
            function = METHODS.get(method)
            if function is None:
                raise ValueError(f"未知 SDK 方法：{method}；可运行 mf --help 查看接口")
            effect = sdk.METHOD_EFFECTS.get(method)
            if effect not in {"read", "write", "control", "local_write"}:
                raise ToolPipelineError("SDK 方法未声明行为类别，调用未执行", code="sdk_method_unclassified")
            arguments = request["arguments"]
            if not isinstance(arguments, dict):
                raise TypeError("arguments 必须是对象")
            if effect == "read":
                read_key = json.dumps([method, arguments], ensure_ascii=False, sort_keys=True, allow_nan=False)
                read_started = datetime.now(timezone.utc).isoformat()
            bound = inspect.signature(function).bind(**arguments)
            bound.apply_defaults()
            normalized = {key: value for key, value in bound.arguments.items() if value is not Ellipsis}
            if effect == "read":
                read_key = json.dumps([method, normalized], ensure_ascii=False, sort_keys=True, allow_nan=False)
                prior_refusal = self.refused_reads.get(read_key)
            self.context.cancellation.raise_if_cancelled()
            current_task = self.context.current_task
            if not method.startswith("session.") and method not in {"skills.save", "skills.restore"} and self.context.task_budget is not None:
                async with self.effect_lock:
                    if self.stopping:
                        return
                    try:
                        await self.context.task_budget()
                        self.sync_deadline()
                    except ToolPipelineError as exc:
                        budget_error = exc
                        raise
            if self.context.read_only and effect in {"write", "local_write"}:
                raise ToolPipelineError("工作区行动接力仅允许只读 SDK。", code="read_scope_required")
            activity = _sdk_activity(name, method, arguments)
            if activity:
                await self.context.report_progress({"activity": activity})
            if self.stopping:
                return
            if method == "session.advance_reads":
                from .task_reads import advance_reads

                if self.running_requests != 1 or any(other != name and not job.done()
                                                     for other, job in self.pending.items()):
                    raise ToolPipelineError("自动补查不能与其他工作区请求并行", code="task_busy")
                self.advancing = True
                try:
                    result = await advance_reads(self, **normalized)
                    if result is None:
                        return
                except ToolPipelineError as exc:
                    if exc.code not in {"invalid_arguments", "task_unavailable", "task_conflict"}:
                        budget_error = exc
                    raise
                except Exception as exc:
                    # 业务错误由子读取编码。传到这里的基础设施错误须交还宿主。
                    budget_error = exc
                    raise
                finally:
                    self.advancing = False
            elif effect == "write":
                async with self.effect_lock:
                    if self.stopping:
                        return
                    # Publish completed reads before the host write barrier;
                    # they must not be attached later with a stale task CAS.
                    await self.flush_task_observations()
                    prepared = await self.effects.prepare(method, normalized, context=self.context)
                    if prepared.effect_plan is not None and prepared.tool.metadata.get("confirmation_required") is False:
                        # 免确认写复用冻结、一次领取和持久回执；本地限流时交还原冻结卡。
                        self.material_write_generation += 1
                        try:
                            # Preparation can await while an older READ finishes.
                            # Freeze its receipt before the admitted write; reads
                            # still in flight now fail the local generation gate.
                            await self.flush_task_observations()
                            executed = await self.effects.execute_confirmed(prepared.effect_plan.plan_id, context=self.context)
                        except _ConfirmationPermitRejected as exc:
                            prepared = replace(prepared, confirmation_retry=exc)
                        else:
                            assert executed.effect_plan is not None
                            self.settled_confirmations.append(executed.effect_plan.plan_id)
                            prepared = replace(executed, effect_plan=None)
                        finally:
                            await self.effects.state_store.commit(self.context.lease, updates=(_PublicationUnprotected("", None),))
                            await self.refresh_task_context()
                    if prepared.effect_plan is not None:
                        self.proposal = prepared
                        self.proposal_request = name
                        self.calls.append({"method": method, "ok": True, "status": "approval_required"})
                        await self.context.report_progress({"activity": _sdk_activity(
                            name, method, arguments, status="approval_required")})
                        self.stop_ready.set()
                        return
                    result = dict(prepared.outcome.public_content)
            else:
                if effect == "read" and not await self.admit_read(name, method, arguments, normalized):
                    return
                operation_id = await self.presentation.begin(method)
                snapshot = await self.presentation.snapshot() if method == "resources.present" and bound.arguments.get("result_ids") else None
                if self.stopping:
                    return
                def invoke():
                    if effect == "local_write":
                        return function(**bound.arguments)  # 内部技能写入不归档。
                    observation.update(method=method, arguments=normalized,
                                       called_at=datetime.now(timezone.utc).isoformat())
                    try:
                        return function(**bound.arguments)
                    except (InterruptedError, MediaLibraryError) as exc:
                        if effect == "read" and (isinstance(exc, InterruptedError) or exc.code == "cancelled"):
                            self.context.cancellation.raise_if_cancelled()
                        raise
                    finally:
                        observation["completed_at"] = datetime.now(timezone.utc).isoformat()
                with call_owner(self.context.owner, session_id=self.context.session_id, publication_check=self.check_publication,
                                cancelled=cancelled, read_checkpoint=remember, delivery_route=self.context.delivery_route,
                                resource_candidates=snapshot, session_call=session_call,
                                user_reply_context=self.context.user_reply_context):
                    result = await asyncio.to_thread(invoke)
                self.context.cancellation.raise_if_cancelled()
                await self.presentation.observed(method, bound.arguments, result, operation_id=operation_id, snapshot=snapshot)
            self.context.cancellation.raise_if_cancelled()
            status = str(result.get("status") or ("partial" if result.get("partial") else "success"))
            ok = result.get("ok") is not False
            # 只有拒绝后新发起的同参数读取可清算；拒绝前已在途的成功不能冒充重试。
            if prior_refusal is not None and ok and self.refused_reads.get(read_key) == prior_refusal:
                self.refused_reads.pop(read_key)
            encoded = json.dumps({**observation, "result": result}, ensure_ascii=False, allow_nan=False).encode()
            read_result = {**result, "ok": ok, "status": status, "summary": result.get("summary") or method}
            activity_status = "failed" if not ok else "partial" if result.get("partial") or status == "partial" else "success"
            if effect == "read":
                state = public_result_state(read_result)
                data = result.get("data")
                if state == "success" and any(source.get(flag) is True
                        for source in (result, data if isinstance(data, dict) else {}) for flag in ("partial", "truncated")):
                    state = "warning"
                # attention/degraded 等业务状态仍供诊断凭证核验；仅把成功外观下的
                # 部分数据降为 partial，不能把展示层 warning 反写成所有业务的状态。
                if state == "warning" and public_result_state({"ok": ok, "status": status}) not in {"warning", "failed"}:
                    status = read_result["status"] = "partial"
                elif state in {"pending", "submitted"}:
                    status = read_result["status"] = state
                activity_status = "failed" if not ok else {"warning": "partial", "pending": "partial", "submitted": "success"}.get(state, state)
            call = {"method": method, "ok": ok, "status": status}
            activity = _sdk_activity(name, method, arguments,
                status=activity_status,
                result=result, scope_summary=_annotate_sdk_scope(call, normalized, result))
            if observation:
                call.update({key: result[key] for key in ("cached", "partial", "truncated", "has_more") if key in result})
        except asyncio.CancelledError:
            stopped.set()
            if checkpoint is not None:
                # 已完成的批内读取仍归档到同一工作区；在途/取消后结果不补发。
                self.write(name, json.dumps(checkpoint, ensure_ascii=False, allow_nan=False).encode())
                call = {"method": method, "ok": checkpoint["result"].get("ok") is not False, "status": "partial", "called_at": observation["called_at"]}
                _annotate_sdk_scope(call, observation["arguments"], checkpoint["result"])
                self.calls.append(call)
                self.completed_responses.append((name, call))
            raise
        except Exception as exc:
            if exc is budget_error or self.quota_stop_request == name:
                raise  # 宿主停止后不再向脚本写响应；SDK 业务错误仍可由脚本捕获。
            message = redact_sensitive_text(getattr(exc, "public_message", None) or str(exc))
            code = str(getattr(exc, "code", None) or type(exc).__name__)
            call = {"method": str(method), "ok": False, "status": code}
            error: dict[str, Any] = {"code": code, "message": message}
            if isinstance(exc, ToolRateLimitError):
                error["rate_limit"] = dict(exc.rate_limit)
            execution_started = getattr(exc, "execution_started", None)
            if isinstance(exc, _ReadPermitRejected):
                self.refused_reads[read_key] = name
                execution_started = False
            if isinstance(execution_started, bool):
                error["execution_started"] = call["execution_started"] = execution_started
            encoded = json.dumps({**observation, "error": error}, ensure_ascii=False).encode()
            if method in METHODS:
                activity_message = ("已达读取额度" if isinstance(exc, _ReadPermitRejected)
                                    and exc.rate_limit.get("reason") == "quota" else message)
                activity = _sdk_activity(name, method, arguments if isinstance(arguments, dict) else {},
                                         status="failed", error=activity_message,
                                         scope_summary=_annotate_sdk_scope(call, {}))
        if read_key and activity:
            # 只读业务观察由宿主生成；不解析脚本输出，也不把写入预览当完成回执。
            call.update(query_key=sha256(read_key.encode()).hexdigest(),
                        summary=activity["label"] + ("：" + activity["summary"] if activity["summary"] else ""),
                        started_at=read_started, completed_at=datetime.now(timezone.utc).isoformat(),
                        execution_started=call.get("execution_started", bool(observation)))
        self.calls.append(call)
        if activity:
            await self.context.report_progress({"activity": activity})
        if observation:
            call["called_at"] = observation["called_at"]
            observations = {} if (identity(current_task) != identity(self.context.current_task)
                or material_write_generation != self.material_write_generation) else read_observations(
                current_task, method, observation["arguments"], read_result)
            if observations:
                from .task_workflow import attach_snapshot
                observations = await attach_snapshot(observations, executor=self.effects, context=self.context, result=read_result)
            # Saving result parts can yield across a write even when the read
            # itself finished earlier.  Publish no stale proof after that await.
            if (identity(current_task) != identity(self.context.current_task)
                    or material_write_generation != self.material_write_generation):
                observations = {}
            patch = observation_patch(current_task, owner=self.context.owner, session_id=self.context.session_id,
                tool=method, call_id=name,
                observations=observations)
            if patch is not None:
                self.patches.append(patch)
        self.write(name, encoded)
        if observation or sdk.METHOD_EFFECTS.get(method) == "write":
            self.completed_responses.append((name, call))
        return call

    async def poll(self):
        next_check = time.monotonic() + _STORAGE_CHECK_SECONDS
        while True:
            if time.monotonic() >= next_check:
                if issue := await asyncio.to_thread(_workspace_storage_issue, self.root):
                    return issue
                next_check = time.monotonic() + _STORAGE_CHECK_SECONDS
            for name, task in tuple(self.pending.items()):
                if task.done():
                    del self.pending[name]
                    task.result()  # 响应写入等基础设施错误交给父端立即停止执行。
            with os.scandir(self.requests_fd) as entries:
                for entry in entries:
                    if len(self.pending) >= 4 or self.stopping or self.advancing:
                        break
                    name = entry.name
                    if not tool_calls.SDK_REQUEST_NAME.fullmatch(name) or name in self.accepted:
                        continue
                    try:
                        os.stat(name, dir_fd=self.responses_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        # 完成只释放并发槽；请求ID在本次执行内不重放，也不与客户端抢删文件。
                        self.accepted.add(name)
                        self.pending[name] = asyncio.create_task(self.dispatch(name))
            await asyncio.sleep(0.020)

    async def close(self, *, archive: bool = True):
        pending = tuple(self.pending.values())
        for task in pending:
            task.cancel()
        results = await asyncio.gather(*pending, return_exceptions=True)
        error = next((result for result in results if isinstance(result, OSError)), None)
        try:
            for name, call in self.completed_responses if archive else ():
                target = self.root / "output" / (uuid.uuid4().hex + ".sdk.json")
                try:
                    # worker 已退出；搬移同一普通文件，客户端的单链接校验保持不变。
                    os.replace(name, target, src_dir_fd=self.responses_fd)
                    call["response_path"] = "/output/" + target.name
                except OSError as exc:
                    error = error or exc
        finally:
            os.close(self.requests_fd)
            os.close(self.responses_fd)
        return error


def _output_preview(path: Path) -> tuple[str, bool]:
    """完整输出保留在文件中；有界读取首尾，避免日志末尾的结论或异常被隐藏。"""
    with path.open(encoding="utf-8", errors="replace") as output:
        head = output.read(_OUTPUT_CHARS + 1)
        if len(head) <= _OUTPUT_CHARS:
            return head, False
        size = os.fstat(output.fileno()).st_size
        gap = f"\n[中间输出已省略；完整文件 {size} bytes]\n"
        tail_chars = (_OUTPUT_CHARS - len(gap)) // 2
        # UTF-8 每字符最多4字节，多读一个字符后按字符截尾，避免切断多字节字符。
        output.seek(max(0, size - (tail_chars + 1) * 4))
        tail = output.read()[-tail_chars:]
        return head[:_OUTPUT_CHARS - len(gap) - len(tail)] + gap + tail, True


# 正常等待给监督进程启动和回收子孙留出时间，收尾再单独限时。
_SUPERVISOR_WALL_GRACE_SECONDS = 10
_SUPERVISOR_TERM_GRACE_SECONDS = 5
_SUPERVISOR_KILL_GRACE_SECONDS = 2


async def _finish_before_cancel[T](operation: asyncio.Future[T]) -> T:
    cancellation = None
    try:
        while True:
            try:
                return await asyncio.shield(operation)
            except asyncio.CancelledError as exc:
                if operation.cancelled():
                    raise
                cancellation = cancellation or exc
    finally:
        if cancellation is not None:
            raise cancellation


async def _reap_supervisor(process: asyncio.subprocess.Process, finished: asyncio.Task[int]) -> OSError | None:
    if process.returncode is not None:
        return None

    signal_error = None
    for stop, grace in ((process.terminate, _SUPERVISOR_TERM_GRACE_SECONDS),
                        (process.kill, _SUPERVISOR_KILL_GRACE_SECONDS)):
        try:
            stop()
        except ProcessLookupError:
            pass  # 进程先于信号退出，仍等候同一个回收任务确认状态。
        except OSError as exc:
            signal_error = signal_error or exc
        await asyncio.wait((finished,), timeout=grace)
        if process.returncode is not None:
            return signal_error
    return TimeoutError("尝试强制停止后仍未确认工作区监督进程退出")


async def _execute(root: Path, arguments: dict, context: ToolCallContext, effects: EffectExecutor,
                   *, lock_fd: int) -> tuple[dict, _SDKRequests]:
    # 线程还在改写工作区时，调用方不能释放工作区锁。
    prepare = asyncio.get_running_loop().run_in_executor(None, _prepare_workspace, root)
    await _finish_before_cancel(prepare)
    context.cancellation.raise_if_cancelled()
    language = arguments.get("language", "python")
    script = root / "run" / ("code.py" if language == "python" else "code.sh")
    script.write_text(arguments["code"], encoding="utf-8")
    script.chmod(0o444)
    command = (["/usr/local/bin/python", "-P", "-B", "-u", "-c",
                "import mf, runpy; runpy.run_path('/run/code.py', init_globals={'mf': mf}, run_name='__main__')"]
               if language == "python" else ["/bin/sh", "/run/code.sh"])
    rpc = _SDKRequests(context, root, effects)
    run_id = uuid.uuid4().hex
    paths = {stream: root / "output" / f"{run_id}.{stream}" for stream in ("stdout", "stderr")}
    timeout = arguments.get("timeout_seconds", 120)
    process = None
    io_error = None
    storage_issue = None
    finished = stopped = poller = stop_ready = None
    supervisor_exited = watchdog_expired = False

    async def start_supervisor(stdout, stderr) -> None:
        nonlocal process, finished
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-B", str(_CHILD),
            "--root", str(root), "--timeout", str(timeout), "--", *command,
            stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            env={"MF_WORKSPACE_PARENT_PID": str(os.getpid())}, start_new_session=True, pass_fds=(lock_fd,),
        )
        finished = asyncio.create_task(process.wait())

    async def finish_execution() -> OSError | None:
        nonlocal supervisor_exited
        supervisor_exited = process is None
        try:
            if poller is not None:
                poller.cancel()
                await asyncio.gather(poller, return_exceptions=True)
            shutdown_error = await _reap_supervisor(process, finished) if process is not None and finished is not None else None
            supervisor_exited = process is None or process.returncode is not None
            # 未确认退出时只关宿主 IPC，监督进程仍持有同一把工作区锁。
            archive_error = await rpc.close() if supervisor_exited else await rpc.close(archive=False)
            return shutdown_error or archive_error
        finally:
            waiters = [task for task in (finished, stopped, stop_ready) if task is not None]
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            if supervisor_exited:
                for name in ("mf-requests", "mf-responses"):
                    shutil.rmtree(root / "run" / name)

    try:
        try:
            with paths["stdout"].open("wb") as stdout, paths["stderr"].open("wb") as stderr:
                paths["stdout"].chmod(0o644)
                paths["stderr"].chmod(0o644)
                # 取消与启动交错时，先接收监督进程句柄，再走同一条收尾路径。
                await _finish_before_cancel(asyncio.create_task(start_supervisor(stdout, stderr)))
                assert finished is not None and process is not None
                rpc.uid = os.geteuid()
                poller = asyncio.create_task(rpc.poll())
                stopped = asyncio.create_task(context.cancellation.wait())
                stop_ready = asyncio.create_task(rpc.stop_ready.wait())
                done, _ = await asyncio.wait((finished, stopped, poller, stop_ready),
                                             return_when=asyncio.FIRST_COMPLETED,
                                             timeout=timeout + _SUPERVISOR_WALL_GRACE_SECONDS)
                context.cancellation.raise_if_cancelled()
                watchdog_expired = not done and process.returncode is None
                if poller.done():
                    storage_issue = poller.result()
        except OSError as exc:
            io_error = exc
        finally:
            cleanup_error = await _finish_before_cancel(asyncio.create_task(finish_execution()))
            io_error = (io_error or cleanup_error) if supervisor_exited else cleanup_error
        context.cancellation.raise_if_cancelled()
        exit_code = process.returncode if process is not None and supervisor_exited else None
        # 每次执行前都会清空 run。只有监督器的本轮标记能说明 124 代表超时。
        timed_out = not watchdog_expired and exit_code == 124 and (root / "run" / "timed-out").is_file()
        data: dict[str, Any] = {"exit_code": exit_code, "timed_out": timed_out,
                "working_directory": "/work", "sdk_calls": rpc.calls}
        for stream, path in paths.items():
            preview, truncated, output_path = "", False, None
            if supervisor_exited:
                try:
                    preview, truncated = _output_preview(path)
                    output_path = "/output/" + path.name
                except OSError as exc:
                    io_error = io_error or exc
            data[stream] = preview
            data[f"{stream}_truncated"] = truncated
            data[f"{stream}_path"] = output_path
        # 短命令可能在首次巡检前退出；已归档的 SDK 响应也计入同一会话。
        if supervisor_exited:
            try:
                storage_issue = storage_issue or await asyncio.to_thread(_workspace_storage_issue, root)
            except OSError as exc:
                io_error = io_error or exc
        context.cancellation.raise_if_cancelled()
        if watchdog_expired:
            data["error"] = {"code": "workspace_supervisor_timeout", "message": "工作区监督进程超过宿主等待期限"}
        elif storage_issue and supervisor_exited:
            data["error"] = {"code": "workspace_storage_limit", "message": storage_issue}
        elif io_error is not None:
            data["error"] = {"code": "workspace_io_error", "message": redact_sensitive_text(str(io_error))}
        elif timed_out:
            data["error"] = {"code": "workspace_timeout", "message": "工作区命令执行超时，已保留停止前的输出和回执。"}
        return data, rpc
    except BaseException as exc:
        if rpc.proposal is not None:
            assert rpc.proposal.effect_plan is not None
            await effects.discard_unpublished_effect(plan=rpc.proposal.effect_plan, context=context)
        error = exc if isinstance(exc, ToolPipelineError) else None
        if error is None and context.read_execution is not None:
            error = context.read_execution[1]
        if error is not None and error.task_patch is None:
            error.task_patch = rpc.task_observations()
        raise


def _workspace_location(owner: str, session_id: str) -> tuple[Path, CrossProcessLock]:
    paths = get_runtime_paths()
    root = workspace_path(paths.runtime_dir, owner, session_id)
    return root, CrossProcessLock("agent-workspace-" + root.name, directory=paths.data_dir)


def workspace_output_available(owner: str, session_id: str, path: str) -> bool:
    """模型请求和调用准入共用同一会话工作区的输出文件检查。"""
    workspace, _ = _workspace_location(owner, session_id)
    source = workspace / path.lstrip("/")
    return source.is_file() and not source.is_symlink()


def clear_workspace(*, owner: str, session_id: str) -> None:
    """取消后等当前命令退出再清理；使用与执行相同的锁，不删除仍在使用的工作区。"""
    root, lock = _workspace_location(owner, session_id)
    deadline = time.monotonic() + 5
    while not lock.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise SessionBusyError("工作区命令仍在停止，请稍后重试")
        time.sleep(0.02)
    try:
        if root.exists():
            shutil.rmtree(root)
    finally:
        lock.release()


async def run_code(pipeline: ToolPipeline, arguments: dict[str, Any], context: ToolCallContext) -> PipelineResult:
    unavailable = workspace_unavailable_reason()
    if unavailable:
        raise ToolPipelineError(unavailable, code="workspace_unavailable")
    root, lock = _workspace_location(context.owner, context.session_id)
    if not lock.acquire(blocking=False):
        raise ToolPipelineError("同一会话的工作区仍有命令执行中", code="workspace_busy")
    try:
        data, rpc = await _execute(root, arguments, context, pipeline, lock_fd=lock.fileno_for_child())
    finally:
        lock.release()
    # 与终端相同，exit_code/stderr 是下一步观察；捕获过的错误不变成永久任务失败。
    proposal = rpc.proposal
    if data.get("error") and proposal is not None:
        assert proposal.effect_plan is not None
        await pipeline.discard_unpublished_effect(plan=proposal.effect_plan, context=context)
        error = data["error"]
        for call in rpc.calls:
            if call.get("status") == "approval_required":
                call.update(ok=False, status=error["code"])
        activity = _sdk_activity(rpc.proposal_request, proposal.tool.name, proposal.arguments,
                                 status="failed", error=error["message"])
        if activity:
            await context.report_progress({"activity": activity})
        proposal = None
    retry = rpc.read_retry if not data.get("error") else None
    resumed_failure = (next((call for call in rpc.calls if call.get("ok") is False), None)
                       if context.read_only and context.lease.continuation_id and retry is None else None)
    if context.read_only and context.lease.continuation_id and data["exit_code"] and resumed_failure is None and retry is None:
        resumed_failure = {"status": "tool_execution_failed"}
    if data.get("error"):
        status, summary = "failed", data["error"]["message"]
    elif proposal:
        status = "approval_required"
        summary = "脚本已在确认处结束，确认后执行预览中的操作；后续命令可读取原工作文件。"
    elif rpc.quota_stop_request is not None:
        status, summary = "rate_limited", "读取受到本地额度限制，脚本已停止。已保留停止前的输出和回执。"
        data["stopped_by"] = "read_quota"
    elif resumed_failure:
        status, summary = resumed_failure["status"], "等待的只读调用未取得完整结果；原执行回执已保留。"
    elif rpc.refused_reads:
        status, summary = "partial", "部分读取受到本地额度限制，尚未完成；已保留各项回执。"
    else:
        status, summary = "success", f"命令已退出（退出码 {data['exit_code']}）"
    content = {"ok": not data.get("error") and rpc.quota_stop_request is None and resumed_failure is None,
               "status": status, "summary": summary, "data": data}
    if proposal is not None:
        assert proposal.effect_plan is not None
        content["approval"] = proposal.effect_plan.public_dict()
    resource_call = any(call["method"] in rpc.presentation.methods for call in rpc.calls)
    candidate_view = await rpc.presentation.turn_view() if resource_call else None
    if rpc.presentation.changed:
        content["candidate_view"] = {key: value for key, value in candidate_view.items() if key != "generation"} if candidate_view else None
    patch = rpc.task_observations()
    # 路径属于隔离工作区，是后续命令的真实输入；不能套用云盘 DTO 的 opaque-ref 隐藏规则。
    safe = _json_safe(content)
    # 公开事件携带实际卡片，模型只读本轮登记事实。Telegram 是否送达由通道确认。
    model = {key: value for key, value in safe.items() if key != "candidate_view"}
    if resource_call:
        model["candidate_view"] = {"ref": candidate_view["ref"], "count": len(candidate_view["items"])} if candidate_view else None
        card_status = (
            f"本轮已登记 {len(candidate_view['items'])} 项可点选候选。正文只说明检索事实，卡片由通道交付。"
            if candidate_view else
            "本轮未登记资源候选卡。若用户要点选且有匹配项，汇总有效 ID 后调用 mf.resources.present。正文只说明检索事实。"
        )
        model["summary"] = f"{summary} {card_status}"
    outcome = ToolOutcome(model_content=json.dumps(model, ensure_ascii=False), public_content=safe)
    return PipelineResult(tool=pipeline.catalog.get(tool_calls.RUN_CODE_TOOL), arguments=arguments,
                          outcome=outcome, task_patch=patch,
                          effect_plan=proposal.effect_plan if proposal else None,
                          confirmation_retry=proposal.confirmation_retry if proposal else None,
                          sdk_read_retry=retry)


def run_code_tool(pipeline: ToolPipeline) -> KernelToolSpec:
    async def read(arguments, context):
        return await run_code(pipeline, arguments, context)

    namespaces = "\n".join(
        f"mf.{name}: {description}"
        for name, description in describe_namespaces().items()
    )
    skills = "\n".join(
        f"/skills/{path.parent.name}/SKILL.md：{next(line for line in path.read_text(encoding='utf-8').splitlines() if line.strip()).lstrip('# ')}"
        for path in sorted(_SKILLS.glob("*/SKILL.md"))
    )
    return KernelToolSpec(
        name=tool_calls.RUN_CODE_TOOL, domain="agent", effect=ToolEffect.READ,
        description=("执行普通 Python 或 Shell。Python 已提供 mf 业务 SDK；每次调用启动新进程，其他变量与 import 不跨调用保留；同一会话的 /work 文件持久保留。"
                     "可 import、读写文件、运行子进程。"
                     "业务接口用 import mf；可用的 /skills 文档见下方目录。"
                     "mf <模块> --help 查看方法用途；调用陌生方法前用 help(mf.<模块>.<方法>) 读取真实签名、参数和返回字段，不猜接口。"
                     "业务数据由 SDK 提供，完整结果可保存 JSON 再分页/关联；工作区无主机凭据和正式媒体访问。"
                     "返回 stdout/stderr/exit_code；非零退出码需检查错误并修正。长输出仅展示头尾并标记中间省略，全文读取返回的文件。"
                     "sdk_calls 的 response_path 是 JSON 归档：成功响应在 result，失败在 error（code/message）；"
                     "json.load(open(response_path))[\"result\"] 与 SDK 返回值相同。called_at 是 SDK 调用时间，不是数据源刷新时间。"
                     "查询短回执的 scope 记录实际库范围、截止日、资源站点和规格筛选条件，null 表示范围未确认。按真实条件和来源回执作答。"
                     "任务资料保存到 /work，已验证的长期经验用 mf.skills 保存；远端写入遵循确认授权。"
                     f"\nSDK 范围：\n{namespaces}\n已安装流程文档：\n{skills}"),
        input_schema={"type": "object", "required": ["code"], "additionalProperties": False, "properties": {
            "code": {"type": "string", "minLength": 1, "maxLength": tool_calls.RUN_CODE_MAX_CHARS},
            "language": {"type": "string", "enum": ["python", "shell"], "default": "python"},
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
        }}, read=read,
        examples=("读取全部收藏并核对每部缺集，保存结果继续查资源", "在工作区汇总、过滤、去重并保存调查资料"),
        metadata={"source_kind": "agent_workspace", "freshness": "derived", "parallel_read": False},
    )
