"""光鸭云盘客户端（基于 guangyaclient 库实现）。

依赖：pip install guangyaclient  (DDSRem-Dev/guangyaclient, MIT, PyPI 0.0.2)
覆盖能力：扫码和短信登录、凭据续签、文件管理、下载直链、秒传、云下载(离线)、分享转存。

对外保持 GuangYaClient 接口稳定，上层 routes 无需改动。
token 持久化于运行数据目录的 guangya_token.json。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import mimetypes
import os
import random
import re
import tempfile
import threading
from base64 import b64decode
from collections import deque
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep, time
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, unquote, urlparse, urlsplit, urlunsplit

import httpx

from app.config import PATHS
from app.logger import get_logger, log_throttled, redact_sensitive_text
from app.modules.process_lock import CrossProcessLock
from app.private_files import protect_private_file

logger = get_logger(__name__)


class DirectoryEntryLimitError(RuntimeError):
    """目录超过调用方读取预算；不是网络或目录损坏故障。"""


class DirectorySnapshotShortPage(RuntimeError):
    """全账号的速查页被截短，不得使用已读的快照片段。"""

    required_requests: int | None = None

    def __init__(self, page: int, received: int, total: int):
        super().__init__("光鸭全账号目录分页缺失或服务端缩页，读取不完整")
        self.page, self.received, self.total = page, received, total


class DirectorySnapshotChangedError(RuntimeError):
    """分页期间目录发生变化；必须丢弃本轮数据并重新证明完整性。"""


class EmptyDirectoryCheckFailed(RuntimeError):
    """空目录回收的写前检查未通过，消息可用于审计。"""


class EmptyDirectoryTimestampChanged(EmptyDirectoryCheckFailed):
    """同一位置的空目录候选返回了较新的时间戳，供调用方只读复核。"""

    def __init__(self, current: GuangYaFile) -> None:
        super().__init__("目录更新时间已变化，已保留")
        self.current = current


class DirectoryTotalChangedError(DirectorySnapshotChangedError):
    """记录变化位置，区分全账号通配列表与指定目录（包括独立的根目录核验）。"""

    def __init__(self, page: int, expected: int, received: int, *, account_wide: bool):
        self.account_wide = account_wide
        scope = "全账号" if account_wide else ""
        super().__init__(f"光鸭{scope}目录分页总数发生变化，读取不完整（第 {page + 1} 页，{expected} → {received}）")


@dataclass
class _AccountPages:
    """两轮清单和根核验共用一个预算。首页决定页宽，续页至多四页在途，仍按页码验收。"""

    remaining: int
    executor: ThreadPoolExecutor | None
    root_types: dict[str, int] = field(default_factory=dict)
    pending: deque[Future] = field(default_factory=deque)
    retried_short_page: bool = False

    def read(self, fetch: Callable[[int], Any], page: int, count: int):
        if not self.pending and self.remaining <= 0:
            raise RuntimeError("光鸭全账号目录快照超过请求预算")
        if not self.executor or page == 0 or count <= 2:
            self.remaining -= 1
            return fetch(page)
        while self.remaining > 0 and len(self.pending) < min(4, count - page):
            self.remaining -= 1
            self.pending.append(self.executor.submit(fetch, page + len(self.pending)))
        return self.pending.popleft().result()

    def finish_round(self) -> None:
        # 丢弃的页同样消耗预算。不能让上一轮请求混进下一轮或来源复核。
        running = [future for future in self.pending if not future.cancel()]
        self.pending.clear()
        if running:
            wait(running)

    def reserve_short_retry(self, page: int, pages: int, *, first_round: bool) -> bool:
        # 预取页已计费，余量须覆盖后续页、第二轮和根目录核验。
        required = (pages - page - 1 - len(self.pending)) + (pages if first_round else 0) + 1
        if self.retried_short_page or self.remaining <= required:
            return False
        self.retried_short_page = True
        self.remaining -= 1
        return True


def _first(raw: dict[str, Any], *keys: str) -> object:
    payloads = [raw]
    data = raw.get("data")
    if isinstance(data, dict):
        payloads.append(data)
    for payload in payloads:
        for key in keys:
            value = payload.get(key)
            if value not in (None, ""):
                return value
    return ""


def _extract_created_share(raw: dict[str, Any]) -> dict[str, str]:
    candidate_id = str(
        _first(raw, "shareId", "shareID", "share_id", "id") or ""
    ).strip()
    share_id = candidate_id if re.fullmatch(r"[A-Za-z0-9_-]{8,256}", candidate_id) else ""
    candidate_url = str(
        _first(raw, "shareUrl", "shareURL", "share_url", "url", "link") or ""
    ).strip()
    # 顶层 ``code`` 常是 HTTP 业务成功码（0/200），不能误当成分享访问码。
    data = raw.get("data")
    candidate_code = str(
        (data.get("code") if isinstance(data, dict) else "") or _first(
            raw,
            "shareCode",
            "share_code",
            "accessCode",
            "access_code",
            "extractCode",
            "extract_code",
            "pwd",
        )
        or ""
    ).strip()
    code = candidate_code if re.fullmatch(r"[A-Za-z0-9]{4,16}", candidate_code) else ""
    share_url = ""
    if candidate_url and len(candidate_url) <= 2048:
        try:
            parsed = urlsplit(candidate_url)
            hostname = (parsed.hostname or "").casefold()
            if (
                parsed.scheme.casefold() == "https"
                and not parsed.username
                and not parsed.password
                and (
                    hostname == "guangyapan.com"
                    or hostname.endswith(".guangyapan.com")
                )
                and parsed.path.startswith("/s/")
            ):
                share_url = urlunsplit(parsed)
        except ValueError:
            share_url = ""
    if not share_url and share_id:
        share_url = f"https://www.guangyapan.com/s/{share_id}#/share"
    return {"share_id": share_id, "share_url": share_url, "access_code": code}


class GuangYaShareError(ValueError):
    """分享业务的可公开错误；不包含 Provider 原始响应或凭据。"""

    def __init__(self, message: str, *, code: str = "precondition_failed"):
        super().__init__(message)
        self.code = code


class IncompleteOfflineTaskListError(RuntimeError):
    """离线任务分页不完整，禁止调用方据此判断任务已消失。"""


def guangya_provider_task_state(response: dict) -> str:
    """归一化 Provider 通用异步任务状态，不套用离线任务状态码。"""
    payload = response.get("data")
    if not isinstance(payload, dict):
        payload = response
    status = str(next((
        payload[key] for key in ("status", "taskStatus", "state")
        if payload.get(key) is not None
    ), "unknown")).strip().casefold()
    completed = status in {"2", "done", "completed", "success", "succeeded", "finished"}
    failed = status in {"3", "failed", "error", "cancelled", "canceled"}
    detail = payload.get("detail")
    if (completed or failed) and isinstance(detail, dict) and detail.get("code") is not None:
        failed = failed or str(detail["code"]).strip() != "0"
    if failed:
        return "failed"
    if completed:
        return "completed"
    if status in {"0", "1", "running", "pending", "queued", "processing", "accepted"}:
        return "running"
    return "unknown"


def guangya_offline_task_state(status: object) -> str:
    """云添加状态是完成依据；进度、目录创建均不能代替服务端终态。

    官方状态：0 排队、1 进行中、2 完成、3 失败、4 取消、5 部分完成。
    部分完成须人工核验，不自动重投或入库；未知状态继续跟踪。
    """
    normalized = str(status).strip().lower()
    if normalized in {"3", "4", "-1", "failed", "error", "cancelled", "canceled", "invalid"}:
        return "failed"
    if normalized in {"5", "partial", "partially_completed"}:
        return "manual_review"
    if normalized in {"2", "completed", "complete", "success", "succeeded", "finished", "done"}:
        return "completed"
    return "downloading"


def guangya_offline_record_id(raw: dict) -> str:
    """提取可用于离线记录操作的任务 ID。"""
    return str(raw.get("taskId") or raw.get("taskID") or raw.get("id") or "").strip()


def verify_guangya_write(
    check: Callable[[], bool], *, cancel_check: Callable[[], None] | None = None,
    attempts: int = 21,
) -> bool:
    """有界重读后置条件以容忍云端索引延迟；绝不重发写请求。"""
    for attempt in range(attempts):
        if cancel_check is not None:
            cancel_check()
        if check():
            return True
        if attempt + 1 < attempts:
            sleep(0.5)
    return False


def close_guangya_client(client: object | None) -> bool:
    """尽力释放短生命周期光鸭 Client，不让清理异常覆盖业务结果。"""
    if client is None:
        return True
    close = getattr(client, "close", None)
    if not callable(close):
        return True
    try:
        closed = close()
    except Exception as exc:
        logger.warning("关闭光鸭 HTTP Client 失败 type=%s", type(exc).__name__)
        return False
    if closed is False:
        logger.warning("关闭光鸭 HTTP Client 失败，已保留句柄供后续重试")
        return False
    return True


def _close_raw_client(raw: object | None) -> bool:
    """释放登录前临时 SDK Client；兼容没有 close 的测试替身。"""
    if raw is None:
        return True
    close = getattr(raw, "close", None)
    if callable(close):
        try:
            closed = close()
        except Exception as exc:
            logger.warning("关闭光鸭 SDK Client 失败 type=%s", type(exc).__name__)
            return False
        if closed is False:
            logger.warning("关闭光鸭 SDK Client 失败，已保留句柄供后续重试")
            return False
    return True


TOKEN_FILE = PATHS.token_file
TOKEN_EXPIRY_MIN = 1_577_836_800  # 2020-01-01T00:00:00Z
TOKEN_EXPIRY_MAX = 4_102_444_800  # 2100-01-01T00:00:00Z
_TOKEN_LOCKS_GUARD = threading.Lock()
_TOKEN_LOCKS: dict[Path, threading.RLock] = {}
_TOKEN_PROCESS_LOCKS: dict[Path, CrossProcessLock] = {}
# 整理与 STRM 链路会创建大量短命客户端，每个实例都会加载一次 token。
# 该指纹只用于抑制重复日志，不参与任何凭据有效性判定。
_LAST_LOGGED_TOKEN_FINGERPRINT: str = ""


_READ_METRICS_MAX_LATENCY_SAMPLES = 1024
_DEFAULT_DIRECTORY_ITEM_LIMIT = 100_000
_READ_RATE_LIMIT_CODES = {"127", "429"}
_READ_RATE_LIMIT_MESSAGE_MARKERS = (
    "操作过于频繁",
    "请求过于频繁",
    "too many requests",
    "rate limit",
)


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """SDK 包装异常共用一次遍历规则，显式 cause 优先并阻止循环引用。"""
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


class _ReadCancelled(RuntimeError):
    """调用方停止扫描；不视为云端失败，也不触发网络重试。"""


def _wait_read_delay(delay: float, *, deadline=None, should_stop=None) -> None:
    """退避和调度共用可中断等待，检查实际醒来时间而非仅检查预计时间。"""
    until = monotonic() + delay
    while True:
        if should_stop and should_stop():
            raise _ReadCancelled()
        now = monotonic()
        if deadline is not None and now >= deadline:
            raise httpx.TimeoutException("光鸭只读请求超过时限")
        remaining = until - now
        if remaining <= 0:
            return
        if deadline is not None:
            remaining = min(remaining, deadline - now)
        sleep(min(remaining, 0.1) if should_stop else remaining)


@dataclass
class _ReadCongestion:
    """仅在服务端限流后调节请求，不给正常读取施加固定 QPS。

    偶发限流仍快速恢复；近期反复受限则沿最近节拍平滑探速，避免恢复
    无限速后再次从最低速开始。温和拥塞降速15%，严重拥塞仍倍增退避；
    稳定窗口后每次增加1请求/秒。
    这些是反馈恢复参数，不是假设服务端具有固定QPS上限。
    """

    interval: float = 0.0
    next_at: float = 0.0
    cooldown_until: float = 0.0
    waiting: list[int] = field(default_factory=lambda: [0, 0], repr=False)
    foreground_streak: int = 0
    generation: int = 0
    successes: int = 0
    ceiling_rate: float = 0.0
    probe_rate: float = 0.0
    rejected_at: float = float("-inf")
    sustained: bool = False
    lock: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def acquire(self, *, background=False, deadline=None, should_stop=None, metrics=None) -> int:
        wait_started = None
        lane = int(background)
        with self.lock:
            self.waiting[lane] += 1
        try:
            while True:
                _wait_read_delay(0, deadline=deadline, should_stop=should_stop)
                with self.lock:
                    now = monotonic()
                    ready_at = max(self.next_at, self.cooldown_until)
                    if deadline is not None and ready_at >= deadline:
                        raise httpx.TimeoutException("光鸭限流等待超过读取时限")
                    delay = ready_at - now
                    if wait_started is None and delay > 0:
                        wait_started = now
                    if delay <= 0:
                        # 拥塞时优先前台，但每连续 3 次前台必须让一个后台通过。
                        # 无拥塞时不串行化请求，也不另加固定 QPS 限额。
                        preferred = int(self.foreground_streak >= 3)
                        if self.interval and lane != preferred and self.waiting[preferred]:
                            if wait_started is None:
                                wait_started = now
                            self.lock.wait(timeout=min(0.1, deadline - now) if deadline else 0.1)
                            continue
                        self.next_at = now + self.interval
                        self.foreground_streak = 0 if background else min(3, self.foreground_streak + 1)
                        return self.generation
                # 不预订未来槽位；醒来重查其它线程的新冷却。多线程等待之和
                # 可超过墙钟耗时，不能当成本轮扫描可直接节省的时间。
                _wait_read_delay(delay, deadline=deadline, should_stop=should_stop)
        finally:
            with self.lock:
                self.waiting[lane] -= 1
                self.lock.notify_all()
            if wait_started is not None and metrics is not None:
                metrics.record_wait(monotonic() - wait_started)

    def defer(self, delay: float) -> None:
        # 服务端明确的冷却独立于探速节拍；迟到的成功不能将它提前解除。
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, monotonic() + delay)

    def rejected(self, generation: int, delay: float) -> None:
        with self.lock:
            if generation != self.generation:
                return  # 同一波在途失败只降速一次，避免 15 个线程叠加退避。
            self.generation += 1
            self.successes = 0
            previous = self.interval
            now = monotonic()
            if not previous and self.probe_rate and now - self.rejected_at < 30:
                previous = 1.0 / self.probe_rate
            self.sustained = now - self.rejected_at < 30 and bool(self.ceiling_rate)
            self.rejected_at = now
            if previous >= 0.125:
                # 连冷启动节拍都无法承载时，保留强退避，不能温和探速耗尽重试。
                self.interval = min(2.0, previous * 2)
                self.ceiling_rate = 0.0
                self.sustained = False
            elif previous:
                self.ceiling_rate = 1.0 / previous
                self.interval = min(2.0, previous / 0.85)
            else:
                self.interval = 0.125
                self.ceiling_rate = 0.0
            self.next_at = max(self.next_at, monotonic() + delay)

    def succeeded(self, generation: int) -> None:
        with self.lock:
            if generation != self.generation or not self.interval:
                return  # 限流前发出的成功响应不能提前解除冷却。
            self.successes += 1
            if self.successes >= (64 if self.sustained else 16):
                self.successes = 0
                if self.ceiling_rate:
                    rate = 1.0 / self.interval + 1.0
                    if rate >= self.ceiling_rate * 1.25:
                        self.interval = 0.0
                        self.probe_rate = rate
                    else:
                        self.interval = 1.0 / rate
                else:
                    self.probe_rate = 1.0 / self.interval
                    self.interval = self.interval / 2 if self.interval > 0.03125 else 0
                self.next_at = min(self.next_at, monotonic() + self.interval)


# 以同一个实际接口为单位共享拥塞状态；不按客户端实例重复计算额度。
_READ_CONGESTION_LOCK = threading.Lock()
_READ_CONGESTION: dict[str, _ReadCongestion] = {}


def _read_congestion(operation: str) -> _ReadCongestion:
    # SDK 的 fs_recycle_files 实际调用 fs_files(dir_type=4)，与目录读取同接口。
    bucket = "list_dir" if operation in {"connection_probe", "list_recycle"} else operation
    with _READ_CONGESTION_LOCK:
        if bucket not in _READ_CONGESTION:
            _READ_CONGESTION[bucket] = _ReadCongestion()
        return _READ_CONGESTION[bucket]


@dataclass
class GuangYaReadMetrics:
    """一次光鸭只读扫描共享的请求计数、预算与分页观测。"""

    requests: int = 0
    pages: int = 0
    retries: int = 0
    rate_limit_retries: int = 0
    failures: int = 0
    read_wait_seconds: float = 0.0
    read_wait_max_seconds: float = 0.0
    read_wait_count: int = 0
    end_without_total: bool = False
    _remaining_requests: int | None = field(default=None, repr=False)
    _page_phase: str = field(default="", repr=False)
    _latencies_ms: list[float] = field(default_factory=list, repr=False)
    _latency_cursor: int = field(default=0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def limit_remaining_requests(self, count: int) -> None:
        with self._lock:
            if self._remaining_requests is None or count < self._remaining_requests:
                self._remaining_requests = count

    def reserve_request(self) -> None:
        # 在发出请求前占用，避免并发读和限流重试穿透复核上限。
        with self._lock:
            if self._remaining_requests is None:
                return
            if self._remaining_requests <= 0:
                raise DirectorySnapshotChangedError("光鸭来源复核超过请求上限，读取不完整")
            self._remaining_requests -= 1

    def record_request(self, elapsed_seconds: float, *, failed: bool = False) -> None:
        latency_ms = max(0.0, float(elapsed_seconds)) * 1000
        with self._lock:
            self.requests += 1
            self.failures += int(failed)
            if len(self._latencies_ms) < _READ_METRICS_MAX_LATENCY_SAMPLES:
                self._latencies_ms.append(latency_ms)
            else:
                # 固定容量环形样本保留最近请求，避免大库扫描观测数据自身无界增长。
                self._latencies_ms[self._latency_cursor] = latency_ms
                self._latency_cursor = (
                    self._latency_cursor + 1
                ) % _READ_METRICS_MAX_LATENCY_SAMPLES

    def record_page(self, phase: str = "") -> None:
        with self._lock:
            self.pages += 1
            self._page_phase = phase

    def page_progress(self) -> tuple[int, str]:
        """扫描进行中只读页数和所在阶段，不排序请求耗时样本。"""
        with self._lock:
            return self.pages, self._page_phase

    def record_retry(self, status_code: int, *, rate_limited: bool = False) -> None:
        with self._lock:
            self.retries += 1
            self.rate_limit_retries += int(rate_limited or status_code == 429)

    def record_wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self.read_wait_seconds += seconds
            self.read_wait_max_seconds = max(self.read_wait_max_seconds, seconds)
            self.read_wait_count += 1

    @staticmethod
    def _percentile(ordered: list[float], percentile: float) -> float:
        if not ordered:
            return 0.0
        index = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * percentile)))
        return round(ordered[index], 1)

    def snapshot(self) -> dict[str, int | float]:
        with self._lock:
            ordered = sorted(self._latencies_ms)
            return {
                "directory_requests": self.requests,
                "scan_pages": self.pages,
                "read_retries": self.retries,
                "rate_limit_retries": self.rate_limit_retries,
                "read_wait_seconds": round(self.read_wait_seconds, 3),
                "read_wait_max_seconds": round(self.read_wait_max_seconds, 3),
                "read_wait_count": self.read_wait_count,
                "read_failures": self.failures,
                "latency_samples": len(ordered),
                "latency_sampled": int(self.requests > len(ordered)),
                "request_p50_ms": self._percentile(ordered, 0.50),
                "request_p95_ms": self._percentile(ordered, 0.95),
                "request_p99_ms": self._percentile(ordered, 0.99),
            }


def _log_token_loaded(fingerprint: str) -> None:
    """token 内容真正变化时才记 INFO，避免实时日志被同一凭据刷屏。"""
    global _LAST_LOGGED_TOKEN_FINGERPRINT
    current = (fingerprint or "")
    if current and current == _LAST_LOGGED_TOKEN_FINGERPRINT:
        logger.debug("光鸭 token 已加载（内容未变化）")
        return
    _LAST_LOGGED_TOKEN_FINGERPRINT = current
    logger.info("光鸭 token 已加载")


def _canonical_token_path(path: Path) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _shared_token_lock(path: Path) -> threading.RLock:
    canonical = _canonical_token_path(path)
    with _TOKEN_LOCKS_GUARD:
        lock = _TOKEN_LOCKS.get(canonical)
        if lock is None:
            lock = threading.RLock()
            _TOKEN_LOCKS[canonical] = lock
        return lock


def _shared_token_process_lock(path: Path) -> CrossProcessLock:
    canonical = _canonical_token_path(path)
    with _TOKEN_LOCKS_GUARD:
        lock = _TOKEN_PROCESS_LOCKS.get(canonical)
        if lock is None:
            lock = CrossProcessLock("guangya-credentials", directory=canonical.parent)
            _TOKEN_PROCESS_LOCKS[canonical] = lock
        return lock


def _token_generation_file(path: Path) -> Path:
    canonical = _canonical_token_path(path)
    return canonical.with_name(f".{canonical.name}.generation")


def _token_file_fingerprint(path: Path) -> str:
    canonical = _canonical_token_path(path)
    try:
        payload = canonical.read_bytes()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise RuntimeError("无法读取光鸭凭据文件") from exc
    return hashlib.sha256(payload).hexdigest()


def read_guangya_credential_generation(path: Path | None = TOKEN_FILE) -> int:
    """读取持久化登录世代，无需打开客户端或访问光鸭。"""
    if path is None:
        return 0
    generation_file = _token_generation_file(path)
    try:
        raw = generation_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise RuntimeError("无法读取光鸭凭据状态") from exc
    try:
        generation = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("光鸭凭据状态已损坏") from exc
    if generation < 0:
        raise RuntimeError("光鸭凭据状态已损坏")
    return generation


def _atomic_write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    temp_file = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        if not protect_private_file(temp_file):
            raise PermissionError("无法收紧光鸭凭据状态文件权限")
        temp_file.replace(path)
    finally:
        try:
            temp_file.unlink()
        except FileNotFoundError:
            pass


def _advance_token_generation(path: Path) -> int:
    """在调用方持有 token 跨进程锁时递增并持久化凭据世代。"""
    canonical = _canonical_token_path(path)
    generation = read_guangya_credential_generation(canonical) + 1
    _atomic_write_text(_token_generation_file(canonical), str(generation))
    return generation


@contextmanager
def _acquire_process_lock(lock: CrossProcessLock):
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


class _ValidationRefreshBlocked(RuntimeError):
    """只读校验期间 SDK 尝试刷新凭证。"""


OFFLINE_CREATE_TASK_URL = "https://api.guangyapan.com/nd.bizcloudcollection.s/v1/create_task"
OFFLINE_DELETE_TASK_URL = "https://api.guangyapan.com/cloudcollection/v2/delete_task"
OFFLINE_FILE_INDEX_KEYS = (
    "fileIndex", "file_index", "fileIdx", "file_idx", "selectIndex", "select_index",
)
OFFLINE_FILE_TREE_KEYS = {"subfiles", "subFiles", "files", "fileList", "file_list"}
OFFLINE_FILE_NAME_KEYS = (
    "name", "fileName", "filename", "file_name", "displayName", "title", "path",
)
OFFLINE_FILE_SIZE_KEYS = ("size", "fileSize", "file_size", "bytes", "length")
OFFLINE_EXCLUDED_INDEX_KEYS = (
    "excludeIndices", "exclude_indices", "excludedIndexes", "excluded_indexes",
)

# guangyaclient 懒加载（未安装时降级，避免阻断其他模块启动）
_RawClient = None


def _load_raw():
    global _RawClient
    if _RawClient is None:
        try:
            from guangyaclient import GuangyaClient as _C
            _RawClient = _C
        except ImportError as e:
            logger.error("未安装 guangyaclient，光鸭功能不可用 type=%s", type(e).__name__)
            raise
    return _RawClient


@dataclass(frozen=True, repr=False)
class GuangYaDeviceCode:
    device_id: str
    device_code: str
    uri: str
    expires_in: int
    interval: int


@dataclass(frozen=True, repr=False)
class GuangYaDeviceGrant:
    device_id: str
    access: str
    refresh: str
    expires_at: float


class GuangYaLoginRequired(RuntimeError):
    """没有可用登录，或续签已被明确拒绝。网络错误不属于此类。"""

    code = "guangya_login_required"
    public_message = "光鸭登录已失效，请重新登录后重试"

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason or self.public_message)


class GuangYaWriteRejected(RuntimeError):
    """Provider 以 HTTP 成功响应拒绝了云端写操作。"""

    def __init__(self, operation: str, *, code: str = "", message: str = "") -> None:
        self.operation = (operation or "write")
        self.code = (code or "").strip()[:40]
        self.public_message = (message or "").strip()[:160]
        detail = f" code={self.code}" if self.code else ""
        super().__init__(f"光鸭写操作被拒绝 operation={self.operation}{detail}")


class GuangYaReadRejected(RuntimeError):
    """Provider 以 HTTP 成功响应拒绝了只读操作。"""

    def __init__(self, operation: str, *, code: str = "", message: str = "") -> None:
        self.operation = (operation or "read")
        self.code = (code or "").strip()[:40]
        normalized_message = (message or "").strip()[:160]
        lowered = normalized_message.lower()
        self.rate_limited = self.code in _READ_RATE_LIMIT_CODES or any(
            token in lowered
            for token in _READ_RATE_LIMIT_MESSAGE_MARKERS
        )
        self.retryable = self.rate_limited or self.code == "101"
        if self.rate_limited:
            public_message = "光鸭请求过于频繁，请稍后重试"
        elif self.code:
            public_message = f"光鸭接口拒绝读取（错误码 {self.code}）"
        else:
            public_message = "光鸭接口拒绝读取"
        super().__init__(public_message)


def _http_status_code(exc: BaseException) -> int:
    response = getattr(exc, "response", None)
    try:
        return int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


_propagate_download_url_failures = ContextVar("guangya_propagate_download_url_failures", default=False)


@contextmanager
def propagate_guangya_download_url_failures() -> Generator[None]:
    """在本次取链 worker 调用内保留暂时故障，供 PlayGy 区分 HTTP 响应。"""
    token = _propagate_download_url_failures.set(True)
    try:
        yield
    finally:
        _propagate_download_url_failures.reset(token)


def is_guangya_read_retryable(exc: Exception) -> bool:
    for current in _exception_chain(exc):
        if isinstance(current, GuangYaReadRejected) and current.retryable:
            return True
        status_code = _http_status_code(current)
        if status_code in {408, 425, 429, 500, 502, 503, 504}:
            return True
        if isinstance(current, httpx.TransportError):
            return True
        name = type(current).__name__.lower()
        if any(token in name for token in ("timeout", "connect", "network", "transport")):
            return True
    return False


def _unauthorized_response(error: BaseException) -> bool:
    return (isinstance(error, GuangYaReadRejected) and error.code == "401") or _http_status_code(error) == 401


def is_guangya_unauthorized(exc: BaseException) -> bool:
    return any(_unauthorized_response(error) for error in _exception_chain(exc))


def guangya_login_required(exc: BaseException) -> bool:
    """仅在常规续签链路结束后判断。续签超时的隐式异常上下文也可能含最初的 401。"""
    return isinstance(exc, GuangYaLoginRequired) or _unauthorized_response(exc)


def _raise_read_rejection(response: object, *, operation: str = "read") -> None:
    """统一识别 HTTP 200 内的业务失败，确保限流能进入正式重试链路。"""
    if not isinstance(response, dict):
        return
    payloads = [response]
    if isinstance(response.get("data"), dict):
        payloads.append(response["data"])
    for payload in payloads:
        message = str(
            payload.get("msg")
            or payload.get("message")
            or response.get("msg")
            or response.get("message")
            or ""
        ).strip()
        for key in ("code", "error_code"):
            if key not in payload:
                continue
            value = payload[key]
            raw_code = str(value).strip()
            if isinstance(value, bool) or raw_code not in {"0", "200"}:
                raise GuangYaReadRejected(operation, code=raw_code, message=message)
        if payload.get("error") or payload.get("errors"):
            raise GuangYaReadRejected(operation, message=message)
        if "success" in payload and payload["success"] is not True:
            raise GuangYaReadRejected(operation, message=message)
        lowered = message.lower()
        if any(
            token in lowered
            for token in _READ_RATE_LIMIT_MESSAGE_MARKERS
        ):
            raise GuangYaReadRejected(operation, message=message)


def _validate_read_response(response: object, *, operation: str = "read") -> None:
    """HTTP 成功不等于读取成功；错误响应不得用于判断空目录或对象已消失。"""
    _raise_read_rejection(response, operation=operation)
    if isinstance(response, list):
        return
    if not isinstance(response, dict) or not response:
        raise RuntimeError("光鸭读取返回无效响应")


def _read_success_acknowledged(response: dict) -> bool:
    return (
        "code" in response or response.get("success") is True
        or str(response.get("msg") or response.get("message") or "").strip().lower()
        in {"success", "ok", "成功"}
    )


def _read_page_has_more(
    response: object, *, count: int, seen: int, page_size: int | None,
    known_total: int | None = None,
) -> bool:
    """当前页缺少分页信息时，优先使用前页已核对的总数。"""
    payload = response.get("data", response) if isinstance(response, dict) else {}
    if isinstance(payload, dict):
        total = payload.get("total")
        if type(total) is int and total > seen:
            return True
        has_more = payload.get("hasMore")
        if isinstance(has_more, bool):
            return has_more
        if type(total) is int and total >= 0:
            return False
    if known_total is not None:
        return seen < known_total
    return bool(count) if page_size is None else count >= page_size


@dataclass
class _ListingProgress:
    """一次完整清单读取的总数、唯一条目数及下一页游标。"""

    label: str
    error: type[RuntimeError] = RuntimeError
    total: int | None = None
    seen: int = 0
    cursor: str = ""

    def advance(self, response, *, count: int, seen: int, page_size: int, use_cursor: bool = False) -> bool:
        data = response.get("data", response) if isinstance(response, dict) else {}
        total = data.get("total") if isinstance(data, dict) else None
        if type(total) is int and total >= 0:
            if self.total is not None and total != self.total:
                raise self.error(f"{self.label}分页总数发生变化，列表不完整")
            self.total = total
        more = _read_page_has_more(response, count=count, seen=seen, page_size=page_size, known_total=self.total)
        if self.seen == seen and (count or more):
            raise self.error(f"{self.label}分页未推进，列表不完整")
        if not more and self.total is not None and seen != self.total:
            raise self.error(f"{self.label}分页条目数与总数不一致，列表不完整")
        if more and use_cursor:
            next_cursor = str(data.get("cursor") or "") if isinstance(data, dict) else ""
            if self.cursor and (not next_cursor or self.cursor == next_cursor):
                raise self.error(f"{self.label}游标未推进，列表不完整")
            self.cursor = next_cursor
        self.seen = seen
        return more


def _validate_write_response(response, *, operation: str) -> None:
    """识别光鸭在 HTTP 200 中返回的业务失败。

    公开 SDK 的部分版本在成功时返回 ``None``，部分版本返回
    ``{"msg": "success"}``。因此这里只拒绝能够确定为失败的结构，
    最终成功仍须由调用方读取远端快照验证。
    """
    if response is None or not isinstance(response, dict):
        return
    payloads = [response]
    data = response.get("data")
    if isinstance(data, dict):
        payloads.append(data)

    success_codes = {"0", "200", "success", "ok"}
    success_messages = {"success", "ok", "成功"}
    failure_message_markers = (
        "失败",
        "未成功",
        "不成功",
        "错误",
        "异常",
        "拒绝",
        "不可用",
        "不能",
    )
    codes: list[str] = []
    messages: list[str] = []
    success_flags: list[bool] = []
    for payload in payloads:
        raw_code = payload.get("code")
        normalized_code = str(raw_code).strip() if raw_code not in (None, "") else ""
        if normalized_code:
            codes.append(normalized_code)
        raw_message = payload.get("msg") or payload.get("message")
        normalized_message = (
            str(raw_message).strip() if raw_message not in (None, "") else ""
        )
        if normalized_message:
            messages.append(normalized_message)
        if isinstance(payload.get("success"), bool):
            success_flags.append(payload.get("success"))

    failure_code = next(
        (code for code in codes if code.casefold() not in success_codes), "",
    )
    def failed_message(message: str) -> bool:
        normalized = message.casefold()
        return any(marker in normalized for marker in failure_message_markers)

    def successful_message(message: str) -> bool:
        normalized = message.casefold()
        return not failed_message(normalized) and (
            normalized in success_messages or normalized.endswith("成功")
        )

    failure_message = next(
        (message for message in messages if not successful_message(message)),
        messages[0] if messages else "",
    )
    if failure_code:
        raise GuangYaWriteRejected(
            operation, code=failure_code, message=failure_message,
        )
    explicit_failure_message = next(
        (message for message in messages if failed_message(message)), ""
    )
    if explicit_failure_message:
        raise GuangYaWriteRejected(
            operation,
            code=codes[0] if codes else "",
            message=explicit_failure_message,
        )
    if any(flag is False for flag in success_flags):
        raise GuangYaWriteRejected(
            operation, code=codes[0] if codes else "", message=failure_message,
        )
    has_explicit_success = bool(codes) or any(success_flags)
    if messages and not has_explicit_success and all(
        not successful_message(message) for message in messages
    ):
        raise GuangYaWriteRejected(
            operation, code="", message=failure_message,
        )


def _extract_task_id(response: object) -> str:
    """从 SDK 多版本响应中提取异步任务编号，不把整个响应交给上层。"""
    if not isinstance(response, dict):
        return ""
    payloads = [response]
    data = response.get("data")
    if isinstance(data, dict):
        payloads.append(data)
    for payload in payloads:
        for key in ("taskId", "taskID", "task_id", "id"):
            value = str(payload.get(key) or "").strip()
            if value:
                return value[:256]
    return ""


@dataclass
class GuangYaFile:
    file_id: str
    name: str
    is_dir: bool
    size: int = 0
    etag: str = ""
    parent_id: str = "0"
    created_at: int = 0
    updated_at: int = 0
    mime_type: str = ""
    extension: str = ""
    md5: str = field(default="", compare=False)


SNAPSHOT_MIN_DIRECTORIES = 64


def directory_fingerprint(files: list[GuangYaFile]) -> tuple[int, str]:
    # 列表和快照可能分别带有或缺少秒传 MD5；按文件自身的比较字段判断目录变化。
    keys = [field.name for field in fields(GuangYaFile) if field.compare]
    payload = [
        {key: getattr(file, key) for key in keys}
        for file in sorted(files, key=lambda file: file.file_id)
    ]
    return len(files), hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def snapshot_directories(
    snapshot: dict[str, GuangYaFile],
    source_id: str,
    observed: dict[str, tuple[int, str]],
) -> dict[str, list[GuangYaFile]]:
    """按真实父目录 ID 投影所选子树，已读目录须与快照逐一吻合。"""
    if source_id != "0" and (
        source_id not in snapshot or not snapshot[source_id].is_dir
    ):
        raise RuntimeError("光鸭全量快照缺少来源目录")
    children: dict[str, list[GuangYaFile]] = {}
    for file in snapshot.values():
        children.setdefault(file.parent_id, []).append(file)
    directories: dict[str, list[GuangYaFile]] = {}
    pending = [source_id]
    while pending:
        parent = pending.pop()
        if parent in directories:
            raise RuntimeError("光鸭来源目录存在循环或重复归属")
        files = children.get(parent, [])
        directories[parent] = files
        pending.extend(file.file_id for file in files if file.is_dir)
    for parent, fingerprint in observed.items():
        if parent not in directories or fingerprint != directory_fingerprint(directories[parent]):
            raise RuntimeError("扫描期间目录状态发生变化：目录读取与全量快照不一致")

    return directories


def _verify_snapshot_roots(
    entries: dict[str, GuangYaFile], roots: dict[str, GuangYaFile],
    root_types: dict[str, int], source_id: str,
    separate_roots: dict[str, GuangYaFile] | None,
) -> None:
    """独立根列表证明缺省父目录归属；普通根的比较规则与两轮快照一致。"""
    expected = {key: item for key, item in entries.items() if item.parent_id == "0"}
    if roots == expected:
        return
    # 保险箱（实测 dirType=20）可只在独立根列表出现。只读全盘盘点
    # 必须单独遍历它。STRM 依赖快照做清理，仍须证明整个来源都在快照内。
    extra = roots.keys() - expected.keys()
    if (
        extra
        and all(roots.get(key) == item for key, item in expected.items())
        and all(roots[key].is_dir and root_types.get(key) == 20 and key not in entries for key in extra)
        and not any(item.parent_id in extra for item in entries.values())
    ):
        if source_id == "0" and separate_roots is not None:
            separate_roots.update((key, roots[key]) for key in extra)
            return
        current = entries.get(source_id) if source_id != "0" else None
        seen: set[str] = set()
        while current and current.is_dir and current.file_id not in seen:
            if current.parent_id == "0" and root_types.get(current.file_id) == 1:
                return
            seen.add(current.file_id)
            current = entries.get(current.parent_id)
    raise DirectorySnapshotChangedError(
        f"光鸭全账号快照与根目录列表不一致（清单 {len(expected)} 项，根目录 {len(roots)} 项），无法确认归属"
    )


@dataclass
class GuangYaSearchHit:
    file: GuangYaFile
    parent_name: str


def normalize_provider_md5(value: str) -> str | None:
    value = value.strip()
    hex_value = value.lower()
    if re.fullmatch(r"[0-9a-f]{32}", hex_value):
        return hex_value
    # SDK 上传元数据也使用 16 字节 MD5 的 Base64 表示。
    if len(value) != 24 or not value.endswith("=="):
        return None
    try:
        digest = b64decode(value, validate=True)
    except ValueError:
        return None
    return digest.hex() if len(digest) == 16 else None


def file_info_or_none(read: Callable[[str], GuangYaFile | None], file_id: str) -> GuangYaFile | None:
    """仅把文件详情接口明确返回的 149 当作缺失，其余读取失败交给调用方。"""
    try:
        return read(file_id)
    except GuangYaReadRejected as exc:
        if exc.operation != "file_info" or exc.code != "149":
            raise
        return None


def file_extension(item: GuangYaFile) -> str:
    """优先使用云端声明的扩展名，缺失时从文件名推断。"""
    declared = (item.extension or "").strip().lower().lstrip(".")
    if declared:
        return declared
    match = re.search(r"[.。．]([A-Za-z0-9]{1,10})$", item.name)
    return match.group(1).lower() if match else ""


def file_snapshot(item: GuangYaFile) -> dict[str, Any]:
    return {
        "file_id": item.file_id,
        "parent_id": item.parent_id,
        "name": item.name,
        "is_dir": item.is_dir,
        "size": max(0, (item.size or 0)),
        "etag": (item.etag or ""),
        "updated_at": max(0, (item.updated_at or 0)),
    }


def cached_list_dir(
    client: "GuangYaClient",
    cache: dict[str, list[GuangYaFile]],
    parent_id: str,
) -> list[GuangYaFile]:
    if parent_id not in cache:
        cache[parent_id] = client.list_dir(parent_id)
    return cache[parent_id]


def _to_int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _video_variant(gcid: str, info: dict, *, original: bool = False, filename: str = "") -> dict:
    """保留真实尺寸和资源身份；同尺寸的原文件与云端转码不能合并。"""
    container = str(info.get("videoType") or (
        Path(filename).suffix.lstrip(".") if original else ""
    )).lower()
    hls = not original and container in {"mpegts", "m3u8", "hls"}
    mime_type = "application/x-mpegURL" if hls else {
        "mp4": "video/mp4", "mov": "video/quicktime", "mkv": "video/x-matroska",
        "matroska": "video/x-matroska", "mpegts": "video/MP2T",
    }.get(container, str(info.get("mimeType") or "") or (
        mimetypes.guess_type(filename)[0] if original else None
    ) or "application/octet-stream")
    resolution = info.get("resolution") or {}
    width = _to_int(resolution.get("width")) or None
    height = _to_int(resolution.get("height")) or None
    return {
        "id": "original" if original else gcid,
        "original": original,
        "label": "原画" if original else str(info.get("resolutionName") or f"{width}×{height}"),
        "width": width, "height": height,
        "video_codec": str(info.get("videoCodec") or "").lower() or None,
        "audio_codec": str(info.get("audioCodec") or "").lower() or None,
        "bitrate": _to_int(info.get("bitRate")) or None,
        "duration": _to_int(info.get("duration")) or None,
        "container": container or None,
        "transport": "hls" if hls else "file",
        "mime_type": mime_type,
    }


def _to_file(raw: dict, parent_id: str = "0") -> GuangYaFile:
    """把光鸭原始文件 dict 转成统一结构。容错取字段。"""
    # resType: 1=文件, 2=文件夹（guangya 约定）
    res_type = raw.get("resType") or raw.get("type")
    is_dir = res_type in (2, "2", "folder", "dir")
    if "isDir" in raw:
        is_dir = bool(raw["isDir"])
    md5 = _first_value(raw, ("md5", "fileMd5", "fileMD5"))
    return GuangYaFile(
        file_id=str(raw.get("fileId") or raw.get("resID") or raw.get("file_id") or raw.get("id") or ""),
        name=str(raw.get("fileName") or raw.get("resName") or raw.get("name") or ""),
        is_dir=is_dir,
        size=int(raw.get("size") or raw.get("fileSize") or 0),
        etag=str(raw.get("etag") or raw.get("gcid") or ""),
        parent_id=str(raw.get("parentId") or raw.get("parentID") or parent_id),
        created_at=max(0, _to_int(_first_value(
            raw, ("ctime", "createTime", "createdAt", "created_at")
        ))),
        updated_at=max(0, _to_int(_first_value(
            raw, ("utime", "updateTime", "updatedAt", "updated_at", "mtime")
        ))),
        mime_type=str(raw.get("mineType") or raw.get("mimeType") or raw.get("mime_type") or ""),
        extension=str(raw.get("ext") or raw.get("extension") or "").lstrip(".").lower(),
        md5=md5 if isinstance(md5, str) else "",
    )


def _detail_file_payload(response) -> dict | None:
    """从文件详情接口的直返或 data.fileInfo 包装中提取真实文件对象。"""
    if not isinstance(response, dict):
        return None
    candidates: list[object] = [response]
    data = response.get("data")
    if isinstance(data, dict):
        candidates.extend((data.get("fileInfo"), data.get("file_info"), data))
    candidates.extend((response.get("fileInfo"), response.get("file_info")))
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        file_id = candidate.get("fileId") or candidate.get("resID") or candidate.get("file_id") or candidate.get("id")
        if str(file_id or "").strip():
            return candidate
    return None


def _first_value(raw: dict, keys: tuple[str, ...]):
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return None


def _offline_file_index(raw: dict) -> int | None:
    """仅缺省索引返回 None；显式非法值使整份清单失败，禁止补零或静默丢弃。"""
    index: int | None = None
    for key in OFFLINE_FILE_INDEX_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        try:
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise TypeError
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            parsed = int(value)
            if parsed < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"解析结果包含无效文件索引: {key}") from None
        # 保持既有字段优先级，但不允许合法别名掩盖另一个显式非法索引。
        if index is None:
            index = parsed
    return index


def _offline_file_name(raw: dict) -> str:
    value = _first_value(raw, OFFLINE_FILE_NAME_KEYS)
    return str(value or "").strip()


def _offline_file_size(raw: dict) -> int:
    return max(0, _to_int(_first_value(raw, OFFLINE_FILE_SIZE_KEYS)))


def _offline_file_excluded(raw: dict) -> bool:
    for key in ("excluded", "isExcluded", "is_excluded", "disabled"):
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    return False


def _offline_is_directory(raw: dict) -> bool:
    item_type = str(
        raw.get("type") or raw.get("fileType") or raw.get("kind") or raw.get("resType") or ""
    ).strip().lower()
    return (
        item_type in ("folder", "dir", "directory", "2")
        or raw.get("isDir") is True
        or any(isinstance(raw.get(key), list) for key in OFFLINE_FILE_TREE_KEYS)
    )


def _excluded_indexes(raw: dict) -> set[int]:
    result: set[int] = set()
    for key in OFFLINE_EXCLUDED_INDEX_KEYS:
        values = raw.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            try:
                result.add(int(value))
            except (TypeError, ValueError):
                continue
    return result


def single_bt_root_file(response: dict) -> dict | None:
    """光鸭单文件 BT 直接放在 data.btResInfo；多文件才携带树/数量字段。

    只识别真实接口的成功信封和完整根文件形状，不把任意空树、缺失多文件树
    或仅有磁力标题的占位响应猜成 index=0。0仅供本地筛选，单文件提交不能携带fileIndexes。
    """
    if not isinstance(response, dict) or response.get("msg") != "success":
        return None
    data = response.get("data")
    if not isinstance(data, dict) or type(data.get("resType")) is not int or data["resType"] != 1:
        return None
    for container in (response, data):
        if any(container.get(key) not in (None, "", "success", "ok") for key in ("msg", "message")):
            return None
        if any(key in container and container[key] not in ("success", "completed", "done")
               for key in ("state", "status")):
            return None
        if container.get("error") or container.get("errors"):
            return None
        if any(key in container and container[key] is not True for key in ("success", "ok")):
            return None
        for key in ("code", "errorCode", "errcode", "errno"):
            if key in container and not (
                type(container[key]) is int and container[key] == 0
                or type(container[key]) is str and container[key] == "0"
            ):
                return None
    info = data.get("btResInfo")
    if not isinstance(info, dict):
        return None
    tree_or_count = (*OFFLINE_FILE_TREE_KEYS, "subfilesNum", "subFilesNum", "fileCount",
                     "file_count", "filesCount", "totalFiles", "fileTree", "file_tree",
                     "children", "items", "resources")
    if any(key in source for source in (response, data, info) for key in tree_or_count) or _offline_is_directory(info):
        return None
    if info.get("isDir") not in (None, False, 0, "0", "false", ""):
        return None
    info_hash = info.get("infoHash")
    name = info.get("fileName")
    size = info.get("fileSize")
    if not isinstance(info_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", info_hash):
        return None
    if (
        not isinstance(name, str) or not name.strip() or name.strip() in (".", "..")
        or any(c in name for c in ("/", "\\", "\x00"))
    ):
        return None
    if isinstance(size, str) and re.fullmatch(r"[0-9]+", size):
        size = int(size)
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return None
    excluded = _excluded_indexes(response) | _excluded_indexes(data) | _excluded_indexes(info)
    if any(index > 0 for index in excluded):
        return None
    for key in OFFLINE_FILE_INDEX_KEYS:
        if key in info and _offline_file_index({key: info[key]}) != 0:
            raise ValueError("单文件 BT 返回非零文件索引")
    return {
        "index": 0, "name": name.strip(), "size": size,
        "excluded": 0 in excluded or _offline_file_excluded(info),
    }


def _collect_offline_files(value, output: list[dict], inherited_excluded: set[int]) -> None:
    if not isinstance(value, dict):
        return
    local_excluded = inherited_excluded | _excluded_indexes(value)
    start = len(output)
    for key, child in value.items():
        if key in OFFLINE_FILE_TREE_KEYS and isinstance(child, list):
            for item in child:
                if not isinstance(item, dict):
                    continue
                if _offline_is_directory(item):
                    # 目录不可选；忽略其占位索引，仍递归校验真实子文件。
                    _collect_offline_files(item, output, local_excluded)
                    continue
                index = _offline_file_index(item)
                if _offline_file_name(item):
                    output.append({
                        "index": index,
                        "name": _offline_file_name(item),
                        "size": _offline_file_size(item),
                        # 缺省索引只能在完整 BT 清单中恢复为零，否则整单拒绝。
                        "excluded": (0 if index is None else index) in local_excluded or _offline_file_excluded(item),
                    })
                _collect_offline_files(item, output, local_excluded)
        elif isinstance(child, dict):
            _collect_offline_files(child, output, local_excluded)
    if "subfilesNum" in value:
        files = output[start:]
        if files and (
            type(value["subfilesNum"]) is not int or value["subfilesNum"] != len(files)
        ):
            raise ValueError("BT 清单文件数量与声明不一致，已阻止提交不完整清单")
        missing = [item for item in files if item["index"] is None]
        # 光鸭省略 fileIndex:0；树展示顺序不等于种子索引顺序。只有叶子总数
        # 与声明一致、其余索引完整覆盖 1..N-1 时，才能唯一确定缺省项为零。
        if (
            len(missing) == 1
            and {item["index"] for item in files if item["index"] is not None}
            == set(range(1, len(files)))
        ):
            missing[0]["index"] = 0


def _offline_create_result(response: Any) -> dict:
    """创建 ACK 只解析一次；无明确受理/拒绝证据时保留未知结果。"""
    payload = response.json() if callable(getattr(response, "json", None)) else response
    payload = payload if isinstance(payload, dict) else {"raw": str(payload)}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    scopes = (data, payload)
    task_ids = list(dict.fromkeys(
        str(item)
        for source in scopes
        for value in map(source.get, ("taskId", "taskID", "task_id", "id"))
        for item in (value if isinstance(value, (list, tuple)) else (value,))
        if not isinstance(item, bool) and str(item).strip().lower() not in {"", "0", "none", "null"}
    ))
    message = str(payload.get("message") or payload.get("msg") or "").strip()

    def error_text(value) -> str:
        if isinstance(value, (list, tuple)):
            return "; ".join(filter(None, map(error_text, value)))
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, default=str) if value else ""
        return "" if value is None or value is False else str(value).strip()

    def normalized_flag(value) -> bool | None:
        if value in (0, 1):
            return bool(value)
        return {
            "0": False, "false": False, "failed": False, "failure": False,
            "fail": False, "error": False, "errored": False,
            "1": True, "true": True, "success": True, "succeeded": True,
            "ok": True, "completed": True, "complete": True,
        }.get(str(value).strip().lower())

    errors = (source.get(key) for source in scopes for key in ("error", "errors"))
    error = next(filter(None, map(error_text, errors)), "")
    flags = (normalized_flag(payload.get("success")), normalized_flag(payload.get("state")))
    accepted = bool(task_ids) or payload.get("code") is not None or message.lower() == "success" or True in flags
    # data.state 是任务运行状态。data.success 可以明确否决外层受理回执。
    rejected = bool(error) or False in flags or normalized_flag(data.get("success")) is False
    code_error = ""
    for code in (data.get("code"), payload.get("code")):
        try:
            if code is None or int(code) in (0, 200):
                continue
            rejected = True
        except (TypeError, ValueError, OverflowError):
            pass  # 畸形 code 只能证明回执不可判读。
        code_error = f"接口返回 code={code}"
    ok = accepted and not rejected and not code_error
    messages = (data.get("message"), data.get("msg"), message)
    reason = next((str(msg) for msg in messages if msg and str(msg).strip().lower() != "success"), "")
    failure = error or reason or code_error or ("接口返回失败" if rejected else "接口返回结果不明确")
    return {
        "ok": ok, "task_ids": task_ids, "response": payload,
        "error": "" if ok else failure,
        "outcome_unknown": not ok and not rejected,
    }


class GuangYaClient:
    """光鸭云盘客户端。"""

    display_name = "光鸭云盘"
    _background_reads = False

    def __init__(self, token_file: Path = TOKEN_FILE, *, background_reads: bool = False):
        self._background_reads = background_reads
        self.token_file = _canonical_token_path(Path(token_file))
        self._token_lock = _shared_token_lock(self.token_file)
        self._token_process_lock = _shared_token_process_lock(self.token_file)
        # 保留旧内部属性名，所有实例现在按真实 token 路径共享同一把锁。
        self._refresh_lock = self._token_lock
        self._request_context = threading.local()
        self._request_policy_lock = threading.RLock()
        self._read_metrics_lock = threading.Lock()
        self._read_metrics: GuangYaReadMetrics | None = None
        self._raw = None
        self._retired_raws: dict[int, object] = {}
        self._last_persisted_token = ""
        self._token_generation = 0
        self._credential_fingerprint = ""
        self._load_token()

    # ===== 底层 client 与 token 持久化 =====
    @staticmethod
    def _expiry_timestamp(value) -> Optional[float]:
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            parsed = float(value)
            return parsed if math.isfinite(parsed) else None
        text = str(value).strip()
        try:
            parsed = float(text)
            return parsed if math.isfinite(parsed) else None
        except ValueError:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None

    @staticmethod
    def _public_expiry_timestamp(value) -> Optional[float]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        parsed = float(value)
        if not math.isfinite(parsed) or not TOKEN_EXPIRY_MIN <= parsed <= TOKEN_EXPIRY_MAX:
            return None
        return int(parsed) if parsed.is_integer() else parsed

    @staticmethod
    def _credential_snapshot(raw) -> tuple[str, str, Optional[float]]:
        return (
            str(getattr(raw, "token", "") or ""),
            str(getattr(raw, "refresh_token_value", "") or ""),
            GuangYaClient._expiry_timestamp(getattr(raw, "token_expires_at", None)),
        )

    @staticmethod
    def _set_authorization(raw, access_token: str) -> None:
        client = getattr(raw, "_client", None)
        headers = getattr(client, "headers", None)
        if headers is not None:
            headers["authorization"] = f"Bearer {access_token}"

    @classmethod
    def _restore_credential_snapshot(
        cls, raw, snapshot: tuple[str, str, Optional[float]]
    ) -> None:
        access, refresh, expires_at = snapshot
        raw.token = access
        raw.refresh_token_value = refresh
        raw.token_expires_at = expires_at
        cls._set_authorization(raw, access)

    @classmethod
    def _refresh_payload(cls, result) -> dict:
        if not isinstance(result, dict):
            return {}
        token_keys = {
            "access_token", "accessToken", "refresh_token", "refreshToken",
            "expires_at", "expiresAt", "expires_in", "expiresIn",
        }
        if token_keys.intersection(result) or isinstance(result.get("token"), str):
            return result
        for key in ("data", "result", "payload", "tokens"):
            nested = result.get(key)
            payload = cls._refresh_payload(nested)
            if payload:
                return payload
        return {}

    @classmethod
    def _apply_refresh_payload(cls, raw, result, previous_access: str) -> None:
        # SDK 直接返回续签 JSON，业务拒绝也可能不抛 HTTP 异常。
        if isinstance(result, dict):
            for part in (result, result.get("data"), result.get("error")):
                if isinstance(part, dict) and any(
                    str(part.get(key)).lower() in {
                        "401", "invalid_grant", "invalid_refresh_token", "refresh_token_expired",
                    }
                    for key in ("code", "error_code", "error")
                ):
                    raise GuangYaLoginRequired("光鸭拒绝续签，未返回新的 access token")
        payload = cls._refresh_payload(result)
        access = payload.get("access_token") or payload.get("accessToken")
        if not access and isinstance(payload.get("token"), str):
            access = payload.get("token")
        refresh = payload.get("refresh_token") or payload.get("refreshToken")
        expires_at = payload.get("expires_at")
        if expires_at in (None, ""):
            expires_at = payload.get("expiresAt")
        parsed_expiry = cls._expiry_timestamp(expires_at)
        if parsed_expiry is None:
            expires_in = payload.get("expires_in")
            if expires_in in (None, ""):
                expires_in = payload.get("expiresIn")
            try:
                duration = float(expires_in) if expires_in is not None else 0
            except (TypeError, ValueError):
                duration = 0
            if math.isfinite(duration) and duration > 0:
                parsed_expiry = time() + duration
        if access:
            raw.token = str(access)
            cls._set_authorization(raw, str(access))
        if refresh:
            raw.refresh_token_value = str(refresh)
        if parsed_expiry is not None:
            raw.token_expires_at = parsed_expiry
        # SDK 可原地更新后返回 None。只有实际轮换 access 才能持久化。
        current = str(getattr(raw, "token", "") or "")
        if not current.strip() or current == previous_access or (access and current != str(access)):
            raise RuntimeError("光鸭刷新未返回新的 access token")

    def _load_token(self) -> None:
        # 与 refresh/login/clear 保持同一锁顺序，避免新实例清理掉另一
        # 进程正在原子替换的临时文件，也保证 generation 与 token 同快照读取。
        with self._token_lock:
            with _acquire_process_lock(self._token_process_lock):
                self._cleanup_token_temp_files()
                self._token_generation = read_guangya_credential_generation(self.token_file)
                if not self.token_file.exists():
                    self._credential_fingerprint = ""
                    return
                try:
                    if not protect_private_file(self.token_file):
                        raise PermissionError("光鸭 token 文件权限不安全")
                    self._credential_fingerprint = _token_file_fingerprint(self.token_file)
                    token_text = self.token_file.read_text(encoding="utf-8")
                    data = json.loads(token_text)
                    access = data.get("access_token", "")
                    refresh = data.get("refresh_token", "")
                    device_id = data.get("device_id", "")
                    expires_at = self._expiry_timestamp(data.get("expires_at"))
                    if access or refresh:
                        Raw = _load_raw()
                        self._raw = Raw(
                            access_token=access or None,
                            refresh_token=refresh or None,
                            device_id=device_id or None,
                        )
                        if expires_at:
                            self._raw.token_expires_at = expires_at
                        self._install_refresh_hook()
                        self._last_persisted_token = str(access or "")
                        _log_token_loaded(self._credential_fingerprint)
                except Exception as e:
                    logger.warning("加载光鸭 token 失败 type=%s", type(e).__name__)

    def _cleanup_token_temp_files(self) -> None:
        pattern = f".{self.token_file.name}.*.tmp"
        generation_file = _token_generation_file(self.token_file)
        generation_pattern = f".{generation_file.name}.*.tmp"
        candidates = {
            *self.token_file.parent.glob(pattern),
            *generation_file.parent.glob(generation_pattern),
        }
        for path in candidates:
            try:
                if path.is_file() and path.parent == self.token_file.parent:
                    path.unlink()
            except OSError:
                logger.warning("清理光鸭 token 临时文件失败: %s", path.name)

    def _credentials_current(self) -> bool:
        token_file = getattr(self, "token_file", None)
        if token_file is None:
            # 兼容只封装 SDK raw client、未经过 __init__ 的轻量实例；
            # 这类实例没有持久化 token 路径，也就不存在跨实例吊销范围。
            return True
        current_generation = read_guangya_credential_generation(token_file)
        instance_generation = getattr(self, "_token_generation", current_generation)
        current_fingerprint = _token_file_fingerprint(token_file)
        instance_fingerprint = getattr(
            self, "_credential_fingerprint", current_fingerprint
        )
        self._token_generation = instance_generation
        self._credential_fingerprint = instance_fingerprint
        return (
            instance_generation == current_generation
            and instance_fingerprint == current_fingerprint
        )

    def _close_or_retire_raw_locked(self, raw: object | None) -> bool:
        """关闭被替换的 SDK Client；失败时保留句柄供 close() 重试。"""
        if raw is None:
            return True
        retired = getattr(self, "_retired_raws", None)
        if retired is None:
            retired = self._retired_raws = {}
        identity = id(raw)
        if _close_raw_client(raw):
            retired.pop(identity, None)
            return True
        retired[identity] = raw
        return False

    def _discard_current_raw_locked(self) -> bool:
        raw = self._raw
        self._raw = None
        return self._close_or_retire_raw_locked(raw)

    def _retry_retired_raws_locked(self) -> bool:
        all_closed = True
        retired = getattr(self, "_retired_raws", None)
        if retired is None:
            retired = self._retired_raws = {}
        for identity, raw in list(retired.items()):
            if _close_raw_client(raw):
                retired.pop(identity, None)
            else:
                all_closed = False
        return all_closed

    def _invalidate_if_stale(self) -> bool:
        lock = getattr(self, "_token_lock", None)
        if lock is None:
            if self._credentials_current():
                return False
            self._discard_current_raw_locked()
            self._last_persisted_token = ""
            return True
        with lock:
            if self._credentials_current():
                return False
            self._discard_current_raw_locked()
            self._last_persisted_token = ""
            return True

    def _token_payload(self) -> dict:
        expires_at = getattr(self._raw, "token_expires_at", None)
        return {
            "access_token": getattr(self._raw, "token", "") or "",
            "refresh_token": getattr(self._raw, "refresh_token_value", "") or "",
            "device_id": getattr(self._raw, "device_id", "") or "",
            "expires_at": expires_at if expires_at is not None else "",
        }

    @staticmethod
    def _mask_token(value: str) -> str:
        token = (value or "")
        if not token:
            return ""
        return "••••" if len(token) <= 4 else f"••••{token[-4:]}"

    def token_status(self, *, valid: Optional[bool] = None) -> dict:
        """返回可公开展示的凭证元数据，永不包含完整 token。"""
        self._invalidate_if_stale()
        raw = self._raw
        access = str(getattr(raw, "token", "") or "") if raw else ""
        refresh = str(getattr(raw, "refresh_token_value", "") or "") if raw else ""
        raw_expiry = getattr(raw, "token_expires_at", None) if raw else None
        expires_at = self._public_expiry_timestamp(raw_expiry)
        expiry_known = raw_expiry in (None, "") or expires_at is not None
        locally_valid = bool(access) and expiry_known and (expires_at is None or time() < expires_at)
        return {
            "has_access_token": bool(access),
            "has_refresh_token": bool(refresh),
            "expires_at": expires_at,
            "valid": locally_valid if valid is None else valid,
            "access_token_masked": self._mask_token(access),
            "refresh_token_masked": self._mask_token(refresh),
        }

    def _write_token_locked(self, *, new_login: bool = False) -> None:
        """在进程内锁和跨进程凭据锁均已持有时原子写入 token。"""
        if not self._raw:
            return
        if not self._credentials_current():
            self._discard_current_raw_locked()
            raise RuntimeError("光鸭登录凭证已撤销，请重新登录")
        data = self._token_payload()
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{self.token_file.name}.",
            suffix=".tmp",
            dir=self.token_file.parent,
        )
        temp_file = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, default=str, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            if not protect_private_file(temp_file):
                raise PermissionError("无法收紧光鸭 token 临时文件权限")
            if new_login:
                # 临时凭据已完整落盘才撤销旧世代。普通续签只轮换文件指纹。
                self._token_generation = _advance_token_generation(self.token_file)
            temp_file.replace(self.token_file)
        finally:
            try:
                temp_file.unlink()
            except FileNotFoundError:
                pass
        self._last_persisted_token = str(data["access_token"] or "")
        self._credential_fingerprint = _token_file_fingerprint(self.token_file)
        logger.info("光鸭 token 已持久化")

    def _save_token(self) -> None:
        with self._token_lock:
            with _acquire_process_lock(self._token_process_lock):
                self._write_token_locked()

    def _install_refresh_hook(self) -> None:
        """让 SDK 的到期刷新和 401 重试在成功后同步持久化。"""
        raw = self._raw
        if not raw or getattr(raw, "_mediaflux_refresh_hook", False):
            return
        original_refresh = raw.refresh_token

        def refresh_and_persist(refresh_token=None):
            with self._token_lock:
                with _acquire_process_lock(self._token_process_lock):
                    if getattr(raw, "_mediaflux_refresh_blocked", False):
                        raise _ValidationRefreshBlocked("SDK 在只读校验期间请求刷新")
                    # 即使 SDK 因 token 尚未到期而准备走快速返回，也必须先复核
                    # 持久化凭据世代与磁盘文件，阻止其他进程已撤销的实例复活。
                    if raw is not self._raw or not self._credentials_current():
                        raise RuntimeError("光鸭登录凭证已变化，请重新加载")
                    current_expiry = self._expiry_timestamp(
                        getattr(raw, "token_expires_at", None)
                    )
                    if (
                        refresh_token is None
                        and not getattr(
                            getattr(self, "_request_context", None), "force_refresh", False
                        )
                        and current_expiry
                        and time() < current_expiry - 60
                    ):
                        return {"access_token": getattr(raw, "token", "")}
                    before = self._credential_snapshot(raw)
                    try:
                        if not (refresh_token or before[1]):
                            raise GuangYaLoginRequired("当前没有可用的 refresh token")
                        result = original_refresh(refresh_token)
                        self._apply_refresh_payload(raw, result, before[0])
                        # Access token 轮换不代表登录身份被替换。保持登录世代不变，
                        # 让同一客户端上的长任务可继续；其他已加载客户端仍会因
                        # token 文件指纹变化而立即失效。
                        self._write_token_locked()
                        return result
                    except Exception as exc:
                        self._restore_credential_snapshot(raw, before)
                        if _http_status_code(exc) == 401:
                            raise GuangYaLoginRequired() from exc
                        raise

        raw.refresh_token = refresh_and_persist
        raw._mediaflux_refresh_hook = True
        self._install_request_retry_policy(raw)

    def _install_request_retry_policy(self, raw) -> None:
        """禁止 SDK 在任意 HTTP 请求内部自动刷新并重放。

        光鸭 SDK 的业务接口当前统一使用 POST，不能按 HTTP method 判断
        是否幂等。明确的业务只读操作由 ``_call_read`` 统一执行拥塞控制
        和有界刷新/重试；移动、删除、创建等写操作始终只发送一次。
        """
        if getattr(raw, "_mediaflux_request_policy", False):
            return
        original_request = getattr(raw, "request", None)
        if not callable(original_request):
            return

        # SDK 把 JSON Content-Type 设为客户端默认值，files= 上传时仍会继承，
        # 导致 multipart 请求体与声明不符。绑定策略时只移除这一默认值，
        # 让 httpx 按 json=/files= 自动编码；显式请求头（如 OSS 上传）不变。
        # 不在每次请求前后切换共享 headers，避免并发 JSON/BT 请求互相污染。
        transport_headers = getattr(getattr(raw, "_client", None), "headers", None)
        if isinstance(transport_headers, httpx.Headers) and (
            transport_headers.get("content-type", "").split(";", 1)[0].strip().lower()
            == "application/json"
        ):
            del transport_headers["content-type"]

        def request_with_policy(url, method="GET", **request_kwargs):
            # SDK 会在 401 后根据 refresh token 自动重放原请求。因为业务
            # 读写都可能是 POST，直接走 SDK 持有的 httpx.Client 发出一次
            # 请求，避免修改共享 refresh_token_value，也避免网络等待期间
            # 占用全局凭据锁。httpx.Client 支持跨线程复用连接池。
            transport = getattr(raw, "_client", None)
            transport_request: Callable[..., httpx.Response] | None = getattr(transport, "request", None)
            if callable(transport_request):
                headers = {
                    "traceparent": f"00-{token_hex(16)}-{token_hex(8)}-01",
                }
                supplied_headers = request_kwargs.pop("headers", None)
                if supplied_headers:
                    headers.update(supplied_headers)
                response = transport_request(
                    method, url, headers=headers, **request_kwargs
                )
                response.raise_for_status()
                return response

            # 测试替身或未来 SDK 没有暴露底层 transport 时，退回实例级锁
            # 保护的旧策略。这里只会串行同一个 raw 实例，不再阻塞共享同一
            # token 文件的其它真实请求。
            request_policy_lock = getattr(self, "_request_policy_lock", None)
            if request_policy_lock is None:
                request_policy_lock = threading.RLock()
                self._request_policy_lock = request_policy_lock
            with request_policy_lock:
                refresh_token = getattr(raw, "refresh_token_value", None)
                raw.refresh_token_value = None
                try:
                    return original_request(url, method, **request_kwargs)
                finally:
                    raw.refresh_token_value = refresh_token

        raw.request = request_with_policy
        raw._mediaflux_request_policy = True

    def begin_read_metrics(self) -> GuangYaReadMetrics:
        collector = GuangYaReadMetrics()
        with self._read_metrics_lock:
            self._read_metrics = collector
        return collector

    def end_read_metrics(self, collector: GuangYaReadMetrics) -> dict[str, int | float]:
        with self._read_metrics_lock:
            if self._read_metrics is collector:
                self._read_metrics = None
        return collector.snapshot()

    def _active_read_metrics(self) -> GuangYaReadMetrics | None:
        lock = getattr(self, "_read_metrics_lock", None)
        if lock is None:
            return None
        with lock:
            return getattr(self, "_read_metrics", None)

    def _refresh_after_unauthorized(self, observed_access_token: str) -> dict:
        """合并并发 401：已有线程完成刷新时直接复用新凭据。"""
        with self._token_lock:
            raw = getattr(self, "_raw", None)
            current_access = str(getattr(raw, "token", "") or "")
            if (
                observed_access_token
                and current_access
                and current_access != observed_access_token
            ):
                return self.token_status(valid=True)
            return self.refresh_now()

    @staticmethod
    def _rate_limit_kind(exc: BaseException) -> str:
        http_limited = False
        for current in _exception_chain(exc):
            if isinstance(current, GuangYaReadRejected) and current.rate_limited:
                return "business"
            http_limited |= _http_status_code(current) == 429
        return "http" if http_limited else ""

    @staticmethod
    def _read_retry_delay(attempt: int, *, rate_limited: bool) -> float:
        if not rate_limited:
            return 0.15
        base = (0.6, 1.2)[min(max(0, attempt), 1)]
        return base + random.uniform(0.0, base * 0.25)

    @staticmethod
    def _retry_after_delay(exc: BaseException) -> float:
        delay = 0.0
        for current in _exception_chain(exc):
            response = getattr(current, "response", None)
            if getattr(response, "status_code", None) in {429, 503}:
                value = str(getattr(response, "headers", {}).get("Retry-After", "")).strip()
                try:
                    if value.isascii() and value.isdigit():
                        seconds = float(value)
                    else:
                        date = parsedate_to_datetime(value)
                        seconds = date.timestamp() - time() if date.tzinfo else 0.0
                    if math.isfinite(seconds):
                        delay = max(delay, seconds)
                except (ValueError, TypeError, OverflowError):
                    pass  # 缺失/非法响应头继续使用原有有界退避。
        return delay

    @staticmethod
    def _is_timeout_error(exc: BaseException) -> bool:
        return any(
            isinstance(current, (TimeoutError, httpx.TimeoutException))
            for current in _exception_chain(exc)
        )

    def _call_read(
        self,
        operation: str,
        callback,
        *,
        deadline: float | None = None,
        refresh_unauthorized: bool | None = None,
        should_stop: Callable[[], bool] | None = None,
    ):
        """对明确的只读操作执行限频、业务响应校验与有界重试。

        限时探测默认跳过 401 续签。交互播放由外层播放线程池限时，可显式
        开启续签；重试仍与首次请求共用截止时间。
        """
        if refresh_unauthorized is None:
            refresh_unauthorized = deadline is None
        congestion = _read_congestion(operation)
        attempt = 0
        while True:
            metrics = self._active_read_metrics()
            if metrics is not None:
                metrics.reserve_request()
            generation = congestion.acquire(
                background=self._background_reads,
                deadline=deadline, should_stop=should_stop, metrics=metrics,
            )
            observed_access_token = str(getattr(getattr(self, "_raw", None), "token", "") or "")
            started = monotonic()
            try:
                result = callback()
                _raise_read_rejection(result, operation=operation)
            except Exception as exc:
                if metrics is not None:
                    metrics.record_request(monotonic() - started, failed=True)
                rate_limit_kind = self._rate_limit_kind(exc)
                rate_limited = bool(rate_limit_kind)
                delay = self._read_retry_delay(attempt, rate_limited=rate_limited)
                retry_after = self._retry_after_delay(exc)
                if retry_after:
                    congestion.defer(retry_after)
                if rate_limited:
                    congestion.rejected(generation, delay)
                retry_limit = 2 if rate_limit_kind == "business" else 1
                if isinstance(exc, GuangYaLoginRequired):
                    raise
                if is_guangya_unauthorized(exc):
                    if not refresh_unauthorized:
                        raise
                    refresh_unauthorized = False
                    status_code = 401
                else:
                    if attempt >= retry_limit or not is_guangya_read_retryable(exc):
                        raise
                    attempt += 1
                    status_code = _http_status_code(exc)
                if metrics is not None:
                    metrics.record_retry(status_code, rate_limited=rate_limited)
                provider_code = (
                    exc.code if isinstance(exc, GuangYaReadRejected) else ""
                )
                retry_reason = provider_code or status_code or "network"
                log_throttled(
                    logger,
                    logging.WARNING,
                    f"guangya-read-retry:{operation}:{retry_reason}:{type(exc).__name__}",
                    "光鸭只读请求瞬时失败，准备重试 operation=%s reason=%s type=%s",
                    operation,
                    retry_reason,
                    type(exc).__name__,
                )
                if status_code == 401:
                    _wait_read_delay(0, deadline=deadline, should_stop=should_stop)
                    self._refresh_after_unauthorized(observed_access_token)
                elif not rate_limited:
                    _wait_read_delay(delay, deadline=deadline, should_stop=should_stop)
            else:
                if metrics is not None:
                    metrics.record_request(monotonic() - started)
                congestion.succeeded(generation)
                return result

    def _ensure_fresh_token(self) -> None:
        if self._invalidate_if_stale():
            raise RuntimeError("光鸭登录凭证已撤销，请重新登录")
        raw = self._raw
        if not raw:
            return
        expires_at = self._expiry_timestamp(getattr(raw, "token_expires_at", None))
        renew_ahead = 60 if getattr(raw, "refresh_token_value", None) else 0
        if expires_at and time() >= expires_at - renew_ahead:
            raw.refresh_token()
        elif str(getattr(raw, "token", "") or "") != self._last_persisted_token:
            self._save_token()

    @property
    def raw(self):
        if self._invalidate_if_stale():
            raise RuntimeError("光鸭登录凭证已撤销，请重新登录")
        if self._raw is None:
            raise GuangYaLoginRequired("光鸭未登录，请先扫码或使用短信登录")
        self._ensure_fresh_token()
        return self._raw

    @property
    def download_url_cache_context(self) -> tuple[str, bool]:
        """已加载凭据的缓存身份；不刷新、不访问磁盘，也不等待凭据锁。"""
        raw = self._raw
        token = str(getattr(raw, "token", "") or "")
        return (
            hashlib.sha256(token.encode("utf-8")).hexdigest()[:24],
            bool(getattr(raw, "download_url_user_agent_bound", False)),
        )

    @property
    def logged_in(self) -> bool:
        self._invalidate_if_stale()
        return self._raw is not None

    @property
    def credential_generation(self) -> int:
        """返回跨进程持久凭据世代，用于绑定短期确认票据。"""
        self._invalidate_if_stale()
        return read_guangya_credential_generation(getattr(self, "token_file", None))

    @property
    def credentials_current(self) -> bool:
        """当前实例是否仍绑定磁盘上的最新凭据快照。

        长生命周期服务可用该只读状态在开始新操作前重建客户端；这里故意
        不调用 ``_invalidate_if_stale``，避免健康检查提前拆除仍被在途操作
        使用的 SDK 连接。
        """
        lock = getattr(self, "_token_lock", None)
        if lock is None:
            return self._credentials_current()
        with lock:
            return self._credentials_current()

    # ===== 登录凭证 =====
    @staticmethod
    def request_device_code() -> GuangYaDeviceCode:
        """使用与短信登录、续签相同的 SDK 客户端身份，申请一次性设备授权。"""
        Raw = _load_raw()
        with Raw() as raw:
            headers = raw._account_headers()
            result = httpx.post(
                "https://account.guangyapan.com/v1/auth/device/code",
                headers=headers, timeout=10,
                json={"client_id": headers["x-client-id"], "scope": "user", "meta": {"device": "MediaFlux"}},
            ).raise_for_status().json()
            uri = result["verification_uri_complete"]
            address = urlsplit(uri)
            code = result["device_code"]
            ttl = int(result["expires_in"])
            if (address.scheme != "https" or address.netloc != "www.guangyapan.com"
                    or not isinstance(code, str) or not code.strip() or ttl <= 0):
                raise ValueError("光鸭设备授权响应无效")
            return GuangYaDeviceCode(raw.device_id, code, uri, min(ttl, 300), max(2, int(result.get("interval", 5))))

    @classmethod
    def poll_device_code(cls, code: GuangYaDeviceCode) -> str | GuangYaDeviceGrant:
        """只交换本次授权，用新访问凭据单独探测根目录，不触碰已登录会话。"""
        Raw = _load_raw()
        with Raw(device_id=code.device_id) as raw:
            headers = raw._account_headers()
            response = httpx.post(
                "https://account.guangyapan.com/v1/auth/token",
                headers=headers, timeout=10,
                json={"client_id": headers["x-client-id"], "device_code": code.device_code,
                      "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
            )
            if response.status_code == 429:
                return "slow_down"
            if response.status_code >= 500:
                return "waiting"
            data = response.json()
            if error := data.get("error"):
                return {
                    "authorization_pending": "waiting", "slow_down": "slow_down",
                    "access_denied": "denied", "authorization_declined": "denied",
                    "expired_token": "expired", "device_code_expired": "expired",
                }.get(error, "failed")
            response.raise_for_status()
            if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("access_token", "refresh_token")):
                return "failed"
            cls._apply_refresh_payload(raw, data, "")
            access, refresh, expiry = cls._credential_snapshot(raw)
            if not expiry or expiry <= time():
                return "failed"
            # 401 必须拒绝本次授权，不能触发 SDK 隐式续签后再保存已失效的旧凭据。
            raw.refresh_token_value = None
            try:
                cls._extract_list(raw.fs_files(parent_id=None, page=0, page_size=1))
            except httpx.TransportError:
                # 此时设备码已兑换，不能再次用它换取凭据。
                return "failed"
            return GuangYaDeviceGrant(code.device_id, access, refresh, expiry)

    def install_device_login(self, grant: GuangYaDeviceGrant, generation: int, authorized: Callable[[], bool]) -> bool:
        Raw = _load_raw()
        tmp = Raw(access_token=grant.access, refresh_token=grant.refresh, device_id=grant.device_id)
        tmp.token_expires_at = grant.expires_at
        return self._install_login(tmp, generation, authorized)

    def _install_login(self, tmp, generation: int | None = None, authorized: Callable[[], bool] | None = None) -> bool:
        """接管临时客户端。设备授权须在持久化锁内重验发码时的登录世代。"""
        try:
            with self._token_lock, _acquire_process_lock(self._token_process_lock):
                current = read_guangya_credential_generation(self.token_file)
                if generation is not None and (current != generation or not authorized or not authorized()):
                    return False
                previous_generation = self._token_generation
                previous_fingerprint = self._credential_fingerprint
                self._token_generation = current
                self._credential_fingerprint = _token_file_fingerprint(self.token_file)
                previous = self._raw
                self._raw = tmp
                try:
                    self._install_refresh_hook()
                    self._write_token_locked(new_login=True)
                except Exception:
                    self._raw = previous
                    self._token_generation = previous_generation
                    self._credential_fingerprint = previous_fingerprint
                    raise
                if previous is not None and previous is not tmp:
                    self._close_or_retire_raw_locked(previous)
                return True
        finally:
            if self._raw is not tmp:
                _close_raw_client(tmp)

    def login_init(self, phone: str) -> dict:
        """初始化短信登录，返回可能需要的 captcha 信息。"""
        Raw = _load_raw()
        tmp = Raw()
        try:
            res = tmp.login_sms_init(phone)
            return res if isinstance(res, dict) else {"raw": str(res)}
        finally:
            _close_raw_client(tmp)

    def send_sms(self, phone: str, captcha_token: str = "") -> dict:
        """发送短信验证码。需先 login_init 拿到 captcha_token。
        发送验证码是登录前操作，用未登录的新实例（self.raw 要求已登录）。"""
        Raw = _load_raw()
        tmp = Raw()
        try:
            res = tmp.login_sms_send(phone, captcha_token)
            return res if isinstance(res, dict) else {"raw": str(res)}
        finally:
            _close_raw_client(tmp)

    def login(self, phone: str, code: str, verification_id: str = "",
              captcha_token: str = "") -> bool:
        """验证码登录。需先 send_sms 拿到 verification_id。

        实测流程：verify(verification_id, code) → 拿 verification_token
        → signin(code, verification_token, "+86 "+phone, captcha_token)。
        signin 的 username 必须用 "+86 "+phone 格式，纯号码会 captcha_invalid。
        """
        Raw = _load_raw()
        tmp = Raw()
        try:
            username = phone if phone.startswith("+") else f"+86 {phone}"
            if verification_id:
                v = tmp.login_sms_verify(
                    verification_id=verification_id, verification_code=code
                )
                vtoken = ""
                if isinstance(v, dict):
                    vtoken = v.get("verification_token") or v.get("token") or ""
                if not vtoken:
                    raise RuntimeError("光鸭验证码未通过，请重新获取验证码")
                tmp.login_sms_signin(
                    verification_code=code,
                    verification_token=vtoken,
                    username=username,
                    captcha_token=captcha_token,
                )
            else:
                tmp.login_sms(username, get_code=lambda: code)
            if not str(getattr(tmp, "token", "") or "").strip():
                raise RuntimeError("光鸭登录未成功，请检查验证码后重试")
        except Exception:
            _close_raw_client(tmp)
            raise
        self._install_login(tmp)
        logger.info("光鸭登录成功 phone=%s****%s", phone[:3], phone[-4:])
        return True

    def refresh_now(self) -> dict:
        """显式刷新凭证，兼容 SDK 原地更新、空返回和嵌套 token payload。"""
        with self._token_lock:
            # 必须在共享锁内复核凭据世代。否则另一个实例可能在本实例
            # 等锁期间清除/轮换 token，本实例随后又用旧 refresh token
            # 把已撤销凭据写回磁盘。
            token_exists = self.token_file.exists()
            ephemeral_credentials = (
                not token_exists
                and self._raw is not None
                and not self._last_persisted_token
                and int(getattr(self, "_token_generation", 0) or 0) == 0
                and not str(getattr(self, "_credential_fingerprint", "") or "")
            )
            if (not self._credentials_current() or not token_exists) and not ephemeral_credentials:
                self._discard_current_raw_locked()
                self._last_persisted_token = ""
                if not token_exists:
                    raise RuntimeError("光鸭登录凭证已撤销，请重新登录")
                self._token_generation = read_guangya_credential_generation(self.token_file)
                self._load_token()
                if self._raw is None:
                    raise RuntimeError("光鸭登录凭证已撤销，请重新登录")
                return self.token_status(valid=True)

            raw = self._raw
            if raw is None:
                raise GuangYaLoginRequired("光鸭未登录，请先扫码或使用短信登录")

            # 多实例共享同一 token 文件。前一个实例可能已在等待锁期间
            # 完成 token 轮换；若磁盘 access token 已不同，直接加载最新
            # 凭证，禁止用旧 refresh token 再次刷新造成轮换竞态。
            try:
                disk = json.loads(self.token_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                disk = {}
            disk_access = str(disk.get("access_token") or "")
            memory_access = str(getattr(raw, "token", "") or "")
            if disk_access and disk_access != memory_access:
                self._load_token()
                return self.token_status(valid=True)

            refresh_token = str(getattr(raw, "refresh_token_value", "") or "")
            if not refresh_token:
                raise GuangYaLoginRequired("当前没有可用的 refresh token")
            # 所有续签均由同一个钩子验证、持久化或回滚，显式传参跳过到期判断。
            self._install_refresh_hook()
            raw.refresh_token(refresh_token)
            return self.token_status(valid=True)

    def probe_connection(self) -> bool:
        """按普通只读链路验证可用性，允许既有 SDK 续签登录态。"""
        if not self.logged_in:
            return False
        response = self._call_read(
            "connection_probe",
            lambda: self.raw.fs_files(parent_id=None, page=0, page_size=1),
        )
        self._extract_list(response)
        return True

    def access_token_validation_status(self) -> Literal["valid", "expired", "invalid", "unknown"]:
        """只读探测当前 Access Token，区分确定失效与本次无法确认。"""
        with self._token_lock:
            self._invalidate_if_stale()
            raw = self._raw
            if raw is None or not raw.token:
                return "invalid"
            expires_at = self._expiry_timestamp(getattr(raw, "token_expires_at", None))
            if expires_at is not None and time() >= expires_at:
                return "expired"
            previous_blocked = bool(getattr(raw, "_mediaflux_refresh_blocked", False))
            raw._mediaflux_refresh_blocked = True
            try:
                response = self._call_read(
                    "connection_probe",
                    lambda: raw.fs_files(parent_id=None, page=0, page_size=1),
                    refresh_unauthorized=False,
                )
                self._extract_list(response)
                return "valid"
            except _ValidationRefreshBlocked:
                logger.warning("光鸭只读校验检测到 SDK 刷新请求，已阻止")
            except Exception as exc:
                if is_guangya_unauthorized(exc):
                    return "invalid"
            finally:
                raw._mediaflux_refresh_blocked = previous_blocked
            return "unknown"

    def clear_tokens(self) -> dict:
        """在跨进程锁内撤销世代并清除内存与磁盘凭证。"""
        with self._token_lock:
            with _acquire_process_lock(self._token_process_lock):
                self._token_generation = _advance_token_generation(self.token_file)
                self._discard_current_raw_locked()
                self._cleanup_token_temp_files()
                try:
                    self.token_file.unlink()
                except FileNotFoundError:
                    pass
                self._last_persisted_token = ""
                self._credential_fingerprint = ""
                logger.info("光鸭登录已清除")
            return self.token_status(valid=False)

    # ===== 目录浏览 =====
    def _iter_directory_pages(
        self,
        parent_id: str | None,
        page_size: int,
        should_stop: Callable[[], bool] | None = None,
        *,
        account: _AccountPages | None = None,
        expected_total: int | None = None,
    ) -> Generator[tuple[Iterator[GuangYaFile], int | None], None, None]:
        """普通浏览允许提前结束；快照和来源复核必须逐页核实成员及总数。"""
        recheck = account is None and expected_total is not None
        strict = account is not None or recheck
        scope = "全账号" if account else "来源"
        fallback_parent = "0" if account else (parent_id or "0")
        seen_ids: set[str] = set()
        yielded = 0
        directory_total = expected_total
        page = 0
        retry_page = False
        phase = ""
        if account:
            phase = "root" if parent_id is None else "account" if expected_total is None else "verify"

        def fetch(index: int, size: int | None = None):
            response = self._call_read(
                "list_dir",
                lambda: self.raw.fs_files(parent_id=parent_id, page=index, page_size=size or page_size),
                should_stop=should_stop,
            )
            metrics = self._active_read_metrics()
            if metrics is not None:
                metrics.record_page(phase)
            return response

        def convert_page(items: list[dict]) -> Iterator[GuangYaFile]:
            nonlocal yielded
            for raw_item in items:
                item = _to_file(raw_item, fallback_parent)
                if strict and not item.file_id:
                    raise RuntimeError(f"光鸭{scope}目录快照条目缺少file_id")
                if strict:
                    # 父目录可省略，但明确返回的数字 0 代表根目录，不能被缺省值覆盖。
                    parents = (raw_item.get("parentId"), raw_item.get("parentID"))
                    expected_parent = item.parent_id if parent_id == "*" else fallback_parent
                    if (recheck and item.file_id == fallback_parent) or any(
                        str(parent) != expected_parent for parent in parents if parent not in (None, "")
                    ):
                        raise DirectorySnapshotChangedError(f"光鸭{scope}目录条目归属发生变化")
                    if account and parent_id is None and type(raw_item.get("dirType")) is int:
                        account.root_types[item.file_id] = raw_item["dirType"]
                if item.file_id and item.file_id in seen_ids:
                    if strict:
                        raise DirectorySnapshotChangedError(f"光鸭{scope}目录快照包含重复file_id")
                    continue
                if item.file_id:
                    seen_ids.add(item.file_id)
                yielded += 1
                yield item

        while True:
            if should_stop and should_stop():
                if strict:
                    raise RuntimeError(f"光鸭{scope}目录快照已取消")
                return
            try:
                if account and not retry_page:
                    count = math.ceil((directory_total or 0) / page_size) if parent_id == "*" else 1
                    response = account.read(fetch, page, count)
                else:
                    retry_page = False
                    response = fetch(page)
            except _ReadCancelled as exc:
                if strict:
                    raise RuntimeError(f"光鸭{scope}目录快照已取消") from exc
                return

            payload = response.get("data", response) if isinstance(response, dict) else {}
            page_total = payload.get("total") if isinstance(payload, dict) else None
            # 光鸭空目录实测返回 {msg: "success", data: {}}。仅允许复核
            # 已经读为空的来源目录；非空、错误响应、全账号清单仍须核实总数。
            if (
                recheck and page == 0 and expected_total == 0
                and isinstance(response, dict) and response.get("data") == {}
                and "total" not in response and "hasMore" not in response
                and _read_success_acknowledged(response)
            ):
                page_total = 0
            valid_total = type(page_total) is int and page_total >= 0
            # 逐目录复核锁定首页总数，续页可省略 total，但不能给出无效或矛盾的值。
            inherited_total = recheck and page > 0 and isinstance(payload, dict) and "total" not in payload
            if strict and not valid_total and not inherited_total:
                raise RuntimeError(f"光鸭{scope}目录快照缺少有效total")
            if valid_total:
                if directory_total is None:
                    directory_total = page_total
                elif page_total != directory_total:
                    raise DirectoryTotalChangedError(
                        page, directory_total, page_total, account_wide=account is not None and parent_id == "*",
                    )

            items = self._extract_list(response)
            if account:
                assert directory_total is not None
                expected_pages = max(1, math.ceil(directory_total / page_size))
                expected_count = max(0, min(page_size, directory_total - page * page_size))
                if parent_id == "*" and len(items) < expected_count:
                    # 首页用于协商页宽，整页消失直接丢弃清单。非空续页
                    # 可在预算内原位补读一次，丢掉本页全部内容，不错用预取页。
                    if not page or not items or not account.reserve_short_retry(
                        page, expected_pages, first_round=expected_total is None,
                    ):
                        raise DirectorySnapshotShortPage(page, len(items), directory_total)
                    retry_page = True
                    metrics = self._active_read_metrics()
                    if metrics is not None:
                        metrics.record_retry(0)
                    continue
                if page >= expected_pages or len(items) != expected_count:
                    raise RuntimeError("光鸭全账号目录分页条数与total不一致")
            before = yielded
            files = convert_page(items)
            if strict:
                # 快照整页核验后才消费；普通读取保留逐项转换与提前结束语义。
                files = list(files)
            else:
                yield files, directory_total

            if not strict and page == 0 and 100 <= len(items) < page_size:
                # 满百的首页可能已达到服务端页上限。首页起点固定为 0，
                # 用实际返回的原始条数作为后续固定页宽，避免按请求大页跳过条目。
                page_size = len(items)
            has_more = _read_page_has_more(
                response, count=len(items), seen=yielded, page_size=page_size,
                known_total=directory_total,
            )
            if account:
                assert directory_total is not None
                if has_more != (yielded < directory_total):
                    raise RuntimeError("光鸭全账号目录分页标记与total不一致")
            else:
                if recheck:
                    assert directory_total is not None
                    if yielded > directory_total:
                        raise DirectorySnapshotChangedError("光鸭目录分页条目数超过总数，读取不完整")
                    more = payload.get("hasMore") if isinstance(payload, dict) else None
                    if isinstance(more, bool) and more != (yielded < directory_total):
                        raise DirectorySnapshotChangedError("光鸭来源目录分页标记与总数不一致")
                if yielded == before and (items or has_more):
                    raise DirectorySnapshotChangedError("光鸭目录分页未推进，已停止读取以避免返回不完整目录")
                if page > 0 and before == page * page_size and len(items) < page_size and has_more:
                    # 已按固定页宽连续读取，继续翻页必然跨过本页的缺口。
                    raise DirectorySnapshotChangedError("光鸭目录出现非末尾短页，读取不完整")
                if not has_more and directory_total is not None and yielded != directory_total:
                    raise DirectorySnapshotChangedError("光鸭目录分页条目数与总数不一致，读取不完整")
                if not has_more and directory_total is None:
                    metrics = self._active_read_metrics()
                    if metrics is not None:
                        metrics.end_without_total = True
                    if page > 0 and 0 < len(items) < page_size:
                        # 直接读首个未见位置。按原页宽请求下一页会跨过缺口，
                        # 例如第二页缺一条时，偏移 200 为空也无法证明 199 为空。
                        try:
                            probe = fetch(yielded, 1)
                        except _ReadCancelled:
                            return
                        tail = probe.get("data", probe) if isinstance(probe, dict) else {}
                        if self._extract_list(probe) or isinstance(tail, dict) and (
                            tail.get("hasMore", False) is not False
                            or "total" in tail and (type(tail["total"]) is not int or tail["total"] != yielded)
                        ):
                            raise DirectorySnapshotChangedError("光鸭目录短页后仍有条目或分页信息矛盾，读取不完整")

            if strict:
                yield iter(files), directory_total
            if not has_more:
                return
            page += 1

    def iter_dir(
        self,
        parent_id: str = "0",
        *,
        should_stop: Callable[[], bool] | None = None,
        max_items: int | None = None,
    ) -> Generator[GuangYaFile, None, None]:
        """逐页迭代目录，并由调用方预算限制条目数而非固定页数。"""
        normalized_parent = parent_id if parent_id != "0" else None
        item_limit = (
            _DEFAULT_DIRECTORY_ITEM_LIMIT
            if max_items is None else max(1, max_items)
        )
        page_size = min(1000, item_limit + 1)
        yielded = 0
        for files, _total in self._iter_directory_pages(
            normalized_parent, page_size, should_stop,
        ):
            for item in files:
                if item_limit is not None and yielded >= item_limit:
                    raise DirectoryEntryLimitError(
                        f"光鸭目录项目超过调用方安全上限 {item_limit}，已停止读取"
                    )
                yield item
                yielded += 1

    def recheck_directory(
        self, parent_id: str, expected_count: int, *, should_stop: Callable[[], bool] | None = None,
    ) -> list[GuangYaFile]:
        """按首次清单的数量复核单个来源目录。允许服务端缩页，不能靠去重凑齐条数。"""
        pages = self._iter_directory_pages(
            None if parent_id == "0" else parent_id, 1000, should_stop,
            expected_total=expected_count,
        )
        return [item for files, _ in pages for item in files]

    def read_directory_snapshot(
        self,
        *,
        request_budget: int,
        max_items: int,
        should_stop: Callable[[], bool] | None = None,
        source_id: str = "0",
        page_executor: ThreadPoolExecutor | None = None,
        separate_roots: dict[str, GuangYaFile] | None = None,
    ) -> dict[str, GuangYaFile] | None:
        """预算内取得连续两轮一致快照。传入 separate_roots 的只读方须另行遍历其中各根。"""
        account = _AccountPages(max(1, request_budget), page_executor)
        last_change: DirectorySnapshotChangedError | None = None
        minimum_budget = 3
        account_page_size = 1000

        def read_round(parent_id, expected_total=None, *, estimate=False):
            nonlocal minimum_budget
            pages = self._iter_directory_pages(
                parent_id, account_page_size, should_stop, account=account, expected_total=expected_total,
            )
            result: dict[str, GuangYaFile] = {}
            try:
                for index, (files, total) in enumerate(pages):
                    assert total is not None
                    if should_stop and should_stop():
                        raise RuntimeError("光鸭全账号目录快照已取消")
                    if estimate and index == 0:
                        required_pages = max(1, math.ceil(total / account_page_size))
                        minimum_budget = 2 * required_pages + 1
                        if total > max_items or minimum_budget > account.remaining + 1:
                            return None, total
                    result.update((item.file_id, item) for item in files)
                return result, len(result)
            finally:
                pages.close()
                account.finish_round()

        changes = 0
        while True:
            try:
                first, total = read_round("*", estimate=True)
                if first is None:
                    if last_change is not None:
                        raise last_change
                    return None
                second, _ = read_round("*", total)
                if first != second:
                    raise DirectorySnapshotChangedError("光鸭全账号目录两轮快照不一致")
                break
            except DirectorySnapshotShortPage as exc:
                # 协商页大小只占请求预算，不消耗目录变化的重试次数。
                # 仅以首次非空首页为线索，丢弃后重新读两轮及独立根目录。
                if last_change is not None:
                    raise last_change
                if account_page_size != 1000 or exc.page or not exc.received or exc.total > max_items:
                    raise
                minimum_budget = 2 * math.ceil(exc.total / exc.received) + 1
                if account.remaining < minimum_budget:
                    exc.required_requests = minimum_budget + 1  # 重开时还要计入探测首页
                    raise
                account_page_size = exc.received
            except DirectorySnapshotChangedError as exc:
                last_change = exc
                changes += 1
                if changes >= 3 or account.remaining < minimum_budget:
                    raise
                logger.info("光鸭目录快照在分页期间变化，丢弃本轮重新核验 attempt=%s remaining=%s reason=%s",
                            changes, account.remaining, exc)

        # 根目录是独立的归属证明。它与通配列表的范围冲突不能靠重读全账号解决。
        roots, _ = read_round(None)
        assert roots is not None
        _verify_snapshot_roots(first, roots, account.root_types, source_id, separate_roots)
        return first

    def list_dir(self, parent_id: str = "0") -> list[GuangYaFile]:
        """完整读取目录全部分页，适合需要完整快照的调用方。"""
        return list(self.iter_dir(parent_id))

    def search_files(
        self, keyword: str, *, page: int = 0, page_size: int = 20,
    ) -> tuple[list[GuangYaSearchHit], bool]:
        """按名称搜索整个账号，页码从 0 开始。"""
        response = self._call_read(
            "search_files",
            lambda: self.raw.request(
                "https://api.guangyapan.com/userres/v1/file/search_files",
                method="POST",
                json={"name": keyword, "page": page, "pageSize": page_size},
                timeout=10,
            ).json(),
        )
        data = response.get("data") if isinstance(response, dict) else None
        # 实测无结果时成功响应只回传 keyword，没有 list。
        if (
            isinstance(data, dict)
            and data.keys() == {"keyword"}
            and isinstance(data["keyword"], str)
            and _read_success_acknowledged(response)
        ):
            return [], False

        rows = self._extract_list(response)
        # 后续页可能省略 total，收到空页才能确认结束。
        has_more = _read_page_has_more(
            response, count=len(rows), seen=page * page_size + len(rows), page_size=None,
        )
        if has_more and not rows:
            raise RuntimeError("光鸭搜索分页未推进")

        hits = []
        for row in rows:
            file = _to_file(row)
            if not file.file_id or not file.name:
                raise RuntimeError("光鸭搜索结果缺少项目标识或名称")
            parent_name = row.get("parentName")
            hits.append(GuangYaSearchHit(file, parent_name if isinstance(parent_name, str) else ""))
        return hits, has_more

    def close(self) -> bool:
        """幂等释放 SDK 底层 httpx 连接池。"""
        with self._token_lock:
            all_closed = self._retry_retired_raws_locked()
            raw = self._raw
            if raw is not None:
                if _close_raw_client(raw):
                    if self._raw is raw:
                        self._raw = None
                else:
                    all_closed = False
            return all_closed and not getattr(self, "_retired_raws", {})

    def create_dir(self, name: str, parent_id: str = "0", *,
                   before_write: Callable[[], None] | None = None) -> str:
        raw = self.raw
        if before_write is not None:
            before_write()
        res = raw.fs_create_dir(
            dir_name=name,
            parent_id=None if parent_id == "0" else parent_id,
            fail_if_name_exist=True,
        )
        _validate_write_response(res, operation="create_dir")
        fid = ""
        if isinstance(res, dict):
            data = res.get("data") or {}
            if isinstance(data, dict):
                fid = str(data.get("fileId") or "")
            if not fid:
                fid = str(res.get("fileId") or res.get("resID") or res.get("file_id") or res.get("id") or "")
        return fid

    def _read_file_detail(
        self, file_id: str, *, deadline: float | None = None, refresh_unauthorized: bool | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict:
        def fetch():
            if deadline is None:
                return self.raw.fs_detail(file_id)
            return self._request_playback_resource(
                "userres/v1/file/get_file_detail", {"fileId": file_id}, deadline=deadline,
            )

        try:
            res = self._call_read("file_info", fetch, deadline=deadline, refresh_unauthorized=refresh_unauthorized,
                                  should_stop=should_stop)
        except Exception as exc:
            if deadline is not None and self._is_timeout_error(exc):
                raise TimeoutError("光鸭文件详情读取超时") from exc
            raise
        _validate_read_response(res)
        return res

    def _file_detail_entry(
        self, file_id: str, *, deadline: float | None = None, require_parent: bool = False,
        should_stop: Callable[[], bool] | None = None,
    ) -> GuangYaFile | None:
        res = self._read_file_detail(file_id, deadline=deadline, should_stop=should_stop)
        payload = _detail_file_payload(res)
        if not payload:
            data = res.get("data") if isinstance(res, dict) else None
            if isinstance(res, dict) and _read_success_acknowledged(res) and (
                data == {} or isinstance(data, dict) and any(
                    key in data and data[key] in (None, {}) for key in ("fileInfo", "file_info")
                )
            ):
                return None
            raise RuntimeError("光鸭文件详情响应不完整，无法确认对象不存在")
        if require_parent:
            # 位置校验不能把缺省或冲突的父 ID 当作根目录，数字 0 仍有效。
            parents = [payload.get(key) for key in ("parentId", "parentID") if payload.get(key) not in (None, "")]
            if not parents or any(
                type(parent) not in (str, int) or not str(parent).strip() or str(parent) != str(parents[0])
                for parent in parents
            ):
                raise EmptyDirectoryCheckFailed("目录位置无法核实，已保留")
        return _to_file(payload)

    def verify_files_departed(
        self, file_ids: set[str], source_dirs: set[str], *, should_stop: Callable[[], bool],
    ) -> None:
        """核实缺失或移出来源。只有原对象允许明确不存在，父链断裂不能证明已移出。"""
        def read(file_id: str) -> GuangYaFile | None:
            return self._file_detail_entry(file_id, require_parent=True, should_stop=should_stop)

        outside = {"0"} - source_dirs
        locations: dict[str, tuple[bool, str]] = {}
        for file_id in sorted(file_ids):
            current = file_info_or_none(read, file_id)
            if current is None:
                continue
            if current.file_id != file_id or current.is_dir:
                raise DirectorySnapshotChangedError("光鸭旧文件身份不一致")
            locations[file_id] = (False, current.parent_id)
            parents: set[str] = set()
            while current.parent_id not in outside:
                parent_id = current.parent_id
                if parent_id in source_dirs:
                    raise DirectorySnapshotChangedError("光鸭清单遗漏仍在来源内的旧文件")
                if not parent_id or parent_id in parents or len(parents) >= 64:
                    raise DirectorySnapshotChangedError("光鸭旧文件父目录链异常")
                parents.add(parent_id)
                current = read(parent_id)
                if current is None or current.file_id != parent_id or not current.is_dir:
                    raise DirectorySnapshotChangedError("光鸭旧文件父目录无法核实")
                locations[parent_id] = (True, current.parent_id)
            outside.update(parents)
        # 共享祖先可能在核对其它文件时移回来源。提交清单前再核对所有
        # 在盘对象及父链，每个 ID 每轮只查一次，两轮共用同一请求上限。
        for file_id, location in locations.items():
            item = read(file_id)
            if item is None or item.file_id != file_id or (item.is_dir, item.parent_id) != location:
                raise DirectorySnapshotChangedError("光鸭旧文件或父目录在核实期间发生变化")

    def file_info(self, file_id: str) -> Optional[GuangYaFile]:
        return self._file_detail_entry(file_id)

    def move(self, file_ids: list[str], parent_id: str) -> bool:
        response = self.raw.fs_move(file_ids, None if parent_id == "0" else parent_id)
        _validate_write_response(response, operation="move")
        return True

    def copy(self, file_ids: list[str], parent_id: str) -> str:
        """复制明确指定的对象并返回 Provider 异步任务编号（若有）。"""
        ids = list(
            dict.fromkeys(item.strip() for item in file_ids if item.strip())
        )
        if not ids:
            raise ValueError("至少选择一个要复制的光鸭对象")
        response = self.raw.fs_copy(
            ids,
            None if (parent_id or "0") == "0" else parent_id,
        )
        _validate_write_response(response, operation="copy")
        return _extract_task_id(response)

    def rename(self, file_id: str, new_name: str) -> bool:
        response = self.raw.fs_rename(file_id, new_name)
        _validate_write_response(response, operation="rename")
        return True

    def delete(self, file_ids: list[str]) -> bool:
        """删除明确指定的云端对象。上层必须先完成权限、快照和确认校验。"""
        ids = list(dict.fromkeys(item.strip() for item in file_ids if item.strip()))
        if not ids:
            return True
        response = self.raw.fs_delete(ids)
        _validate_write_response(response, operation="delete")
        return True

    def iter_recycle(
        self,
        *,
        page_size: int = 200,
        max_items: int = 20_000,
    ) -> Iterator[GuangYaFile]:
        """完整、安全地分页读取回收站；超过预算时显式失败而非静默截断。"""
        safe_page_size = max(1, min((page_size or 200), 200))
        safe_limit = max(1, min((max_items or 20_000), 100_000))
        page = 0
        yielded = 0
        seen_ids: set[str] = set()
        progress = _ListingProgress("光鸭回收站")
        while True:
            response = self._call_read(
                "list_recycle",
                lambda page=page: self.raw.fs_recycle_files(
                    page=page,
                    page_size=safe_page_size,
                ),
            )
            metrics = self._active_read_metrics()
            if metrics is not None:
                metrics.record_page()
            items = self._extract_list(response)
            for raw_item in items:
                item = _to_file(raw_item)
                if item.file_id and item.file_id in seen_ids:
                    continue
                if yielded >= safe_limit:
                    raise RuntimeError(
                        f"光鸭回收站对象超过安全上限 {safe_limit}，已停止读取"
                    )
                if item.file_id:
                    seen_ids.add(item.file_id)
                yielded += 1
                yield item
            if not progress.advance(response, count=len(items), seen=yielded, page_size=safe_page_size):
                return
            page += 1

    def list_recycle(self, *, max_items: int = 20_000) -> list[GuangYaFile]:
        return list(self.iter_recycle(max_items=max_items))

    def restore_from_recycle(self, file_ids: list[str]) -> str:
        ids = list(
            dict.fromkeys(item.strip() for item in file_ids if item.strip())
        )
        if not ids:
            raise ValueError("至少选择一个要恢复的光鸭对象")
        response = self.raw.fs_recycle(ids)
        _validate_write_response(response, operation="recycle_restore")
        return _extract_task_id(response)

    def clear_recycle_bin(self) -> str:
        response = self.raw.fs_clear_recycle_bin()
        _validate_write_response(response, operation="recycle_clear")
        return _extract_task_id(response)

    def task_status(self, task_id: str) -> dict:
        normalized = (task_id or "").strip()
        if not normalized:
            raise ValueError("光鸭任务编号不能为空")
        response = self._call_read(
            "task_status", lambda: self.raw.get_task_status(normalized)
        )
        _validate_read_response(response)
        if not isinstance(response, dict):
            raise RuntimeError("光鸭任务状态返回无效响应")
        return response

    @property
    def supports_atomic_empty_directory_delete(self) -> bool:
        """Provider 是否提供带版本前置条件的原子空目录删除。"""
        raw = self._raw
        return bool(raw and callable(getattr(raw, "fs_delete_empty", None)))

    @property
    def supports_guarded_empty_directory_delete(self) -> bool:
        """是否可在版本与双重空目录复核后安全移入光鸭回收站。

        新版 Provider 优先使用原子 ``fs_delete_empty``；旧版公开 SDK 仅有
        ``fs_delete`` 时，仍可在同一客户端锁内执行详情、空目录、详情、空目录
        四次复核后删除。该回退不会把来源根或非空目录交给宽泛删除接口。
        """
        raw = self._raw
        return bool(
            raw
            and (
                callable(getattr(raw, "fs_delete_empty", None))
                or callable(getattr(raw, "fs_delete", None))
            )
        )

    @staticmethod
    def _assert_empty_directory_snapshot(
        current: GuangYaFile | None,
        *,
        file_id: str,
        expected_etag: str,
        expected_updated_at: int,
        expected_location: tuple[str, str] | None,
    ) -> None:
        if current is None or not current.is_dir:
            raise EmptyDirectoryCheckFailed("目录状态已变化，已保留")
        if expected_location is not None and (
            current.file_id != file_id or (current.parent_id, current.name) != expected_location
        ):
            raise EmptyDirectoryCheckFailed("目录身份或位置已变化，已保留")
        if (expected_etag or expected_location is not None) and (current.etag or "") != expected_etag:
            raise EmptyDirectoryCheckFailed("目录版本已变化，已保留")
        if expected_updated_at and (current.updated_at or 0) != expected_updated_at:
            if (
                expected_location is not None and not expected_etag and not current.etag
                and (current.updated_at or 0) > expected_updated_at
            ):
                raise EmptyDirectoryTimestampChanged(current)
            raise EmptyDirectoryCheckFailed("目录更新时间已变化，已保留")

    def delete_empty_directory(
        self,
        file_id: str,
        *,
        expected_etag: str = "",
        expected_updated_at: int = 0,
        expected_location: tuple[str, str] | None = None,
    ) -> bool:
        """复核空目录后移入回收站，调用方可额外锁定父 ID 与名称。"""
        with self._token_lock:
            try:
                normalized_id = (file_id or "").strip()
                expected_etag = (expected_etag or "").strip()
                try:
                    expected_updated_at = max(0, (expected_updated_at or 0))
                except (TypeError, ValueError):
                    expected_updated_at = 0
                if not normalized_id:
                    raise EmptyDirectoryCheckFailed("空目录标识无效")
                if not expected_etag and not expected_updated_at:
                    raise EmptyDirectoryCheckFailed("目录缺少可验证的版本信息，已保留")
                if expected_location is not None and not all(expected_location):
                    raise EmptyDirectoryCheckFailed("目录位置无效，已保留")
                if self._invalidate_if_stale():
                    raise EmptyDirectoryCheckFailed("光鸭登录凭证已撤销，请重新登录")
                self._ensure_fresh_token()
                raw = self._raw
                if raw is None:
                    raise EmptyDirectoryCheckFailed("光鸭未登录，请先扫码或使用短信登录")
                conditional_delete = getattr(raw, "fs_delete_empty", None)
                fallback_delete = getattr(raw, "fs_delete", None)
                if not callable(conditional_delete) and not callable(fallback_delete):
                    raise EmptyDirectoryCheckFailed("当前光鸭 Provider 不支持空目录删除，已保留")

                def verify_empty() -> None:
                    current = (
                        self.file_info(normalized_id) if expected_location is None
                        else self._file_detail_entry(normalized_id, require_parent=True)
                    )
                    self._assert_empty_directory_snapshot(
                        current,
                        file_id=normalized_id,
                        expected_etag=expected_etag,
                        expected_updated_at=expected_updated_at,
                        expected_location=expected_location,
                    )
                    if self.list_dir(normalized_id):
                        raise EmptyDirectoryCheckFailed("目录已包含内容，已保留")

                verify_empty()
                if not callable(conditional_delete):
                    # 旧版 SDK 无条件删除前再次复核版本与内容，尽量缩短竞态窗口。
                    verify_empty()
            except (EmptyDirectoryCheckFailed, DirectorySnapshotChangedError, GuangYaReadRejected, GuangYaLoginRequired) as exc:
                # 只标记写前检查。请求发出后的异常必须交给审计读回，不能重放。
                setattr(exc, "provider_write_not_started", True)
                raise
            except Exception as exc:
                # 网络异常正文可能带有请求参数。
                failure = EmptyDirectoryCheckFailed(f"光鸭目录回收前核验失败（{type(exc).__name__}），已保留")
                setattr(failure, "provider_write_not_started", True)
                raise failure from exc

            if callable(conditional_delete):
                result = conditional_delete(
                    normalized_id,
                    expected_etag=expected_etag or None,
                    expected_updated_at=expected_updated_at or None,
                )
                failure_prefix = "光鸭原子空目录删除失败"
            else:
                assert callable(fallback_delete)
                result = fallback_delete([normalized_id])
                failure_prefix = "光鸭空目录回收站删除失败"
            if result is False:
                raise RuntimeError(f"{failure_prefix}，目录已保留")
            try:
                _validate_write_response(result, operation="delete_empty_directory")
            except GuangYaWriteRejected as exc:
                raise RuntimeError(f"{failure_prefix}：{exc.public_message or exc.code}") from exc
        return True

    # ===== 链接转存 =====
    def inspect_share(self, share_url: str, page_size: int = 200, max_pages: int = 10) -> dict:
        """完整解析分享顶层文件与内部转存令牌；分页未完成时拒绝返回快照。"""
        inspected, access_token = self._read_share_files(
            share_url,
            page_size=page_size,
            max_pages=max_pages,
        )
        return {**inspected, "access_token": access_token}

    def list_share_files(self, share_url: str, page_size: int = 100,
                         max_pages: int = 10) -> dict:
        """只读分页读取分享顶层文件，结果不包含任何访问令牌。"""
        inspected, _access_token = self._read_share_files(
            share_url,
            page_size=page_size,
            max_pages=max_pages,
        )
        return inspected

    def _read_share_files(self, share_url: str, page_size: int,
                          max_pages: int) -> tuple[dict, str]:
        """读取和转存检查共用完整分页；令牌仅供内部使用。"""
        share_id, code = self._parse_share(share_url)
        if not share_id:
            raise ValueError("无法识别光鸭分享 ID")
        page_size = max(1, min((page_size or 100), 200))
        max_pages = max(1, min((max_pages or 10), 50))
        Raw = _load_raw()
        token_resp = Raw.share_access_token(share_id, code)
        access_token = self._extract_share_token(token_resp)
        if not access_token:
            raise RuntimeError(self._extract_message(token_resp) or "分享链接无效或提取码错误")
        files: dict[str, dict] = {}
        progress = _ListingProgress("光鸭分享文件")
        for page in range(1, max_pages + 1):
            response = Raw._public_post(
                "https://api.guangyapan.com/nd.bizuserres.s/v1/get_share_page_files_list",
                {"accessToken": access_token, "parentId": "", "cursor": progress.cursor,
                 "pageSize": page_size, "orderBy": 0, "sortType": 0},
            ) if progress.cursor else Raw.share_files_list(
                access_token, page=page, page_size=page_size,
            )
            raw_files = self._extract_list(response)
            for raw in raw_files:
                item = self._to_share_file(raw)
                if not item["id"]:
                    raise RuntimeError("光鸭分享文件缺少标识，无法建立完整快照")
                files.setdefault(item["id"], item)
            if not progress.advance(response, count=len(raw_files), seen=len(files), page_size=page_size, use_cursor=True):
                break
        else:
            raise RuntimeError("光鸭分享文件达到安全分页上限，未返回不完整快照")
        return ({
            "share_id": share_id,
            "code_required": bool(code),
            "files": list(files.values()),
            "count": len(files),
            "has_more": False,
        }, access_token)

    def restore_share(self, access_token: str, file_ids: list[str],
                      target_dir_id: str = "0", *,
                      cancel_check: Callable[[], None] | None = None) -> dict:
        """把已解析分享中的指定文件转存到目标目录。"""
        selected = list(dict.fromkeys(item.strip() for item in file_ids if item.strip()))
        if not selected:
            return {"success": False, "error": "至少选择一个文件", "count": 0}
        try:
            raw = self.raw
        except Exception as exc:  # 凭据准备失败时尚未发送转存请求。
            logger.warning("光鸭转存准备失败 type=%s", type(exc).__name__)
            return {"success": False, "retry_safe": True, "error": "光鸭登录凭据暂不可用", "count": 0}
        if cancel_check:
            cancel_check()
        result = raw.share_restore(
            access_token=access_token,
            file_ids=selected,
            parent_id=target_dir_id if target_dir_id != "0" else "",
        )
        if not isinstance(result, dict):
            result = {}
        message = self._extract_message(result)
        code = result.get("code")
        explicit_failure = result.get("success") is False or code is not None
        try:
            _validate_write_response(result, operation="share_restore")
        except GuangYaWriteRejected as exc:
            message = exc.public_message or message
            data = result.get("data")
            explicit_failure = explicit_failure or bool(exc.code) or (
                isinstance(data, dict) and data.get("success") is False
            )
        else:
            success = (
                result.get("success") is True
                or str(result.get("msg", "")).lower() == "success"
                or code in (0, 200, "0", "200")
            )
            if success:
                logger.info(f"光鸭转存成功: {len(selected)} 项 → {target_dir_id}")
                return {"success": True, "retry_safe": False, "count": len(selected)}
        return {
            "success": False,
            "retry_safe": explicit_failure,
            "error": message or (
                "光鸭转存失败" if explicit_failure else "光鸭转存结果不明确"
            ),
            "count": 0,
        }

    @staticmethod
    def _validate_account_read_response(response: object, *, require_data: bool = False) -> dict:
        """账号资料与权益读取不能把 HTTP 200 中的业务错误当作成功资料。"""
        if not isinstance(response, dict) or not response:
            raise RuntimeError("光鸭账号接口返回无效响应")
        payloads = [response]
        if "data" in response:
            if not isinstance(response["data"], dict):
                raise RuntimeError("光鸭账号接口返回无效数据")
            payloads.append(response["data"])
        elif require_data:
            raise RuntimeError("光鸭账号接口未返回资料")
        _validate_read_response(response)
        acknowledged = "code" in response or response.get("success") is True
        if require_data and not _read_success_acknowledged(response):
            raise RuntimeError("光鸭账号接口未确认读取成功")
        identity_keys = (
            "sub", "userId", "user_id", "nickname", "nickName", "username",
            "userName", "name", "phone_number", "phone", "email",
        )
        has_identity = any(
            isinstance(payload.get(key), str) and payload[key].strip()
            for payload in payloads for key in identity_keys
        )
        if not require_data and not acknowledged and not has_identity:
            raise RuntimeError("光鸭账号接口未返回资料")
        return response

    def account_info(self) -> dict:
        """读取账号资料；使用受控请求，纠正 SDK user_info 使用 POST 并丢弃 HTTP 状态。"""
        def fetch():
            raw = self.raw
            response = raw.request(
                "https://account.guangyapan.com/v1/user/me",
                method="GET",
                headers=raw._account_headers(),
                timeout=15,
            )
            return self._validate_account_read_response(response.json())

        return self._call_read("account_info", fetch)

    def share_account_key(self) -> str:
        """用已认证账号的稳定 ID 标识转存范围，不使用 token 或显示资料。"""
        identity = _first(self.account_info(), "sub", "userId", "user_id")
        if type(identity) not in (str, int) or not (value := str(identity).strip()):
            raise ValueError("光鸭账号资料没有可用的账号标识")
        return hashlib.sha256(f"guangya-account\0{value}".encode()).hexdigest()

    def account_storage_info(self) -> dict:
        """读取容量、会员状态和实际回报的流量账本，容量单位为字节。"""
        def fetch():
            response = self.raw.request(
                "https://api.guangyapan.com/assets/v1/get_assets",
                method="POST",
                json={"needRights": True, "needTrafficData": True},
                timeout=15,
            )
            return self._validate_account_read_response(response.json(), require_data=True)

        return self._call_read("account_storage_info", fetch)

    def account_rights_info(self) -> dict:
        """通过当前账号会话读取可用权益和操作上限。"""
        def fetch():
            response = self.raw.request(
                "https://api.guangyapan.com/nd.bizassets.s/v1/get_user_rights",
                method="POST",
                json={},
                timeout=15,
            )
            return self._validate_account_read_response(response.json(), require_data=True)

        return self._call_read("account_rights_info", fetch)

    def list_user_shares(self, *, max_items: int = 2_000) -> list[dict]:
        """完整读取当前账号创建的分享，保留原始结构供领域层私有解析。"""
        safe_limit = max(1, min((max_items or 2_000), 10_000))
        page_size = 100
        page = 0
        result: dict[str, dict] = {}
        progress = _ListingProgress("光鸭分享")
        while True:
            response = self._call_read(
                "list_user_shares",
                lambda page=page: self.raw.share_user_list(
                    page=page,
                    page_size=page_size,
                ),
            )
            metrics = self._active_read_metrics()
            if metrics is not None:
                metrics.record_page()
            items = self._extract_list(response)
            for item in items:
                share_id = str(
                    item.get("id")
                    or item.get("shareId")
                    or item.get("shareID")
                    or item.get("share_id")
                    or ""
                ).strip()
                identity = share_id or hashlib.sha256(
                    json.dumps(
                        item,
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ).encode("utf-8")
                ).hexdigest()
                result.setdefault(identity, dict(item))
                if len(result) > safe_limit:
                    raise RuntimeError(
                        f"光鸭分享数量超过安全上限 {safe_limit}，已停止读取"
                    )
            if not progress.advance(response, count=len(items), seen=len(result), page_size=page_size):
                return list(result.values())
            page += 1

    def create_user_share(
        self,
        file_ids: list[str],
        *,
        title: str,
        validate_duration: int = 0,
        code: str = "",
        auto_fill_code: bool = True,
        max_restore_count: int = 0,
        allow_download: bool = True,
    ) -> dict:
        ids = list(
            dict.fromkeys(item.strip() for item in file_ids if item.strip())
        )
        if not ids:
            raise ValueError("至少选择一个要分享的光鸭对象")
        normalized_code = (code or "").strip()
        response = self.raw.share_create(
            ids,
            title=(title or "").strip(),
            validate_duration=max(0, (validate_duration or 0)),
            code=normalized_code,
            auto_fill_code=auto_fill_code and not bool(normalized_code),
            max_restore_count=max(0, (max_restore_count or 0)),
            download_type=1 if allow_download else 0,
        )
        # 分享 data.code 是提取码，不属于响应错误码命名空间。
        envelope = dict(response) if isinstance(response, dict) else {}
        if isinstance(envelope.get("data"), dict):
            envelope["data"] = {key: value for key, value in envelope["data"].items() if key != "code"}
        _validate_write_response(envelope, operation="share_create")
        return response if isinstance(response, dict) else {}

    def user_share_snapshot(self) -> dict:
        """完整读取自有分享；share_id 是撤销管理 ID，不是公开链接 ID。"""
        if not self.logged_in:
            raise GuangYaShareError("光鸭账号尚未连接")
        generation = self.credential_generation
        items = []
        for raw in self.list_user_shares(max_items=2_000):
            identity = str(_first(raw, "id") or "").strip()
            if not identity:
                raise GuangYaShareError("光鸭分享列表缺少管理标识，无法确认完整快照", code="unavailable")
            items.append({
                "share_id": identity,
                "title": str(_first(raw, "title", "shareName", "name") or "").strip(),
                "status": str(_first(raw, "status", "shareStatus", "state") or "").strip(),
                "created_at": str(_first(raw, "createTime", "createdAt", "created_at", "shareTime") or ""),
                "expires_at": str(_first(raw, "expireTime", "expiresAt", "expiredAt", "invalidTime") or ""),
                "updated_at": str(_first(raw, "updateTime", "updatedAt", "updated_at") or ""),
                "file_count": max(0, min(_to_int(_first(raw, "fileCount", "resCount", "count", "resourceCount")), 1_000_000)),
            })
        if len({item["share_id"] for item in items}) != len(items):
            raise GuangYaShareError("光鸭分享管理标识重复，无法确认完整快照", code="unavailable")
        self._require_share_generation(generation)
        return {"credential_generation": generation, "items": items}

    def _require_share_generation(self, expected: int) -> None:
        if not self.logged_in or self.credential_generation != expected:
            raise GuangYaShareError("光鸭登录凭据已变化，请重新读取后确认", code="confirmation_stale")

    @staticmethod
    def _share_ids(values: list[str], label: str) -> list[str]:
        if (not isinstance(values, list) or not 1 <= len(values) <= 100
                or any(not isinstance(value, str) or not value.strip() for value in values)):
            raise GuangYaShareError(f"{label} 必须包含 1 到 100 个非空真实 ID")
        return list(dict.fromkeys(value.strip() for value in values))

    def prepare_user_share(self, file_ids: list[str], *, title: str = "", expires_days: int = 0,
                           access_code: str = "", auto_access_code: bool = True,
                           max_restore_count: int = 0, allow_download: bool = True) -> dict:
        """冻结真实对象和分享策略，不创建链接或维护第二份确认计划。"""
        ids = self._share_ids(file_ids, "file_ids")
        if not isinstance(title, str) or len(title.strip()) > 180:
            raise GuangYaShareError("分享标题必须是最多 180 字符的文本")
        if type(expires_days) is not int or not 0 <= expires_days <= 3650:
            raise GuangYaShareError("expires_days 必须在 0 到 3650 之间")
        if isinstance(access_code, str):
            access_code = access_code.strip()
        if not isinstance(access_code, str) or access_code and not re.fullmatch(r"[A-Za-z0-9]{4,16}", access_code):
            raise GuangYaShareError("access_code 必须是 4 到 16 位字母或数字")
        if type(auto_access_code) is not bool or type(allow_download) is not bool:
            raise GuangYaShareError("auto_access_code 和 allow_download 必须是布尔值")
        if type(max_restore_count) is not int or not 0 <= max_restore_count <= 1_000_000:
            raise GuangYaShareError("max_restore_count 必须在 0 到 1000000 之间")
        if not self.logged_in:
            raise GuangYaShareError("光鸭账号尚未连接")
        generation = self.credential_generation
        items = []
        for identity in ids:
            item = self.file_info(identity)
            if item is None or item.file_id != identity:
                raise GuangYaShareError("选择的分享对象不存在，请重新读取目录", code="confirmation_stale")
            items.append(file_snapshot(item))
        self._require_share_generation(generation)
        title = title.strip() or str(items[0]["name"] or "MediaFlux 分享") + (f" 等 {len(items)} 项" if len(items) > 1 else "")
        title = " ".join(redact_sensitive_text(title).split())[:180] or "MediaFlux 分享"
        return {"credential_generation": generation, "items": items, "policy": {
            "title": title, "expires_days": expires_days, "access_code": access_code,
            "auto_access_code": auto_access_code and not bool(access_code),
            "max_restore_count": max_restore_count, "allow_download": allow_download,
        }}

    def prepare_user_share_revoke(self, share_ids: list[str]) -> dict:
        """按管理 ID 冻结选中分享，不按标题、序号或公开链接 ID 猜测。"""
        ids = self._share_ids(share_ids, "share_ids")
        snapshot = self.user_share_snapshot()
        by_id = {item["share_id"]: item for item in snapshot["items"]}
        if any(identity not in by_id for identity in ids):
            raise GuangYaShareError("选择的分享已不在列表，请重新读取后确认", code="confirmation_stale")
        return {**snapshot, "items": [by_id[identity] for identity in ids]}

    def submit_prepared_user_share(self, snapshot: dict, *, revoke: bool = False,
                                   cancel_check: Callable[[], None] | None = None) -> dict:
        """复验冻结快照后写一次；受理、验证成功、写后未知分别返回。"""
        self._require_share_generation(snapshot["credential_generation"])
        expected = snapshot["items"]
        if revoke:
            current = self.prepare_user_share_revoke([item["share_id"] for item in expected])
            matches = all(
                all(live[key] == item[key] for key in ("share_id", "title", "status", "updated_at"))
                for live, item in zip(current["items"], expected)
            )
        else:
            current = self.prepare_user_share([item["file_id"] for item in expected], **snapshot["policy"])
            matches = current["policy"] == snapshot["policy"] and all(
                live[key] == value
                for live, item in zip(current["items"], expected)
                for key, value in item.items()
                if key not in {"etag", "updated_at"} or value
            )
        if not matches or current["credential_generation"] != snapshot["credential_generation"]:
            raise GuangYaShareError("光鸭分享对象或策略已变化，请重新预检", code="confirmation_stale")
        if cancel_check is not None:
            cancel_check()
        self._require_share_generation(snapshot["credential_generation"])
        receipt: dict[str, Any] = {"count": len(expected), "verified": False, "verification_pending": True}
        if not revoke:
            receipt.update({key: snapshot["policy"][key] for key in ("title", "expires_days", "allow_download")},
                           share_url="", access_code="")
        try:
            if revoke:
                self.delete_user_shares([item["share_id"] for item in expected])
            else:
                policy = snapshot["policy"]
                raw = self.create_user_share([item["file_id"] for item in expected], title=policy["title"],
                    validate_duration=policy["expires_days"], code=policy["access_code"],
                    auto_fill_code=policy["auto_access_code"], max_restore_count=policy["max_restore_count"],
                    allow_download=policy["allow_download"])
                created = _extract_created_share(raw)
                receipt.update(share_url=created["share_url"], access_code=created["access_code"],
                               verified=bool(created["share_url"]))
        except GuangYaWriteRejected:
            raise
        except Exception as exc:
            logger.warning("光鸭分享操作结果未知 type=%s", type(exc).__name__)
            return {**receipt, "ok": False, "status": "outcome_unknown",
                    "error": "光鸭分享操作结果未知，请先查询分享列表，勿重复提交"}
        if revoke:
            selected = {item["share_id"] for item in expected}
            for attempt in range(20):
                try:
                    current = self.user_share_snapshot()
                    if current["credential_generation"] != snapshot["credential_generation"]:
                        break
                    receipt["verified"] = selected.isdisjoint(item["share_id"] for item in current["items"])
                except Exception:
                    break  # 撤销已受理，回读失败仍须保留原受理回执。
                if receipt["verified"]:
                    break
                if attempt < 19:
                    sleep(0.5)
        receipt["verification_pending"] = not receipt["verified"]
        return {**receipt, "ok": True, "status": "completed" if receipt["verified"] else "accepted"}

    def delete_user_shares(self, share_ids: list[str]) -> bool:
        ids = list(
            dict.fromkeys(item.strip() for item in share_ids if item.strip())
        )
        if not ids:
            raise ValueError("至少选择一个要撤销的光鸭分享")
        response = self.raw.share_delete(ids)
        _validate_write_response(response, operation="share_delete")
        return True

    def upload_local_file(
        self,
        file_path: str | Path,
        *,
        name: str = "",
        parent_id: str = "0",
        chunk_size: int | str | float = 5 * 1024 * 1024,
    ) -> dict:
        """单次建任务，复用 SDK 秒传/分片原语；调用方负责路径和落盘核验。"""
        from base64 import b64encode

        def validate(response, operation):
            _validate_write_response(response, operation=operation)
            if isinstance(response, dict) and any(
                payload.get("error") or payload.get("errors")
                for payload in (response, response.get("data"))
                if isinstance(payload, dict)
            ):
                raise GuangYaWriteRejected(operation, code="provider_error")

        path = Path(file_path)
        file_size = path.stat().st_size
        chunk_size = max(1024 * 1024, min(int(chunk_size), 64 * 1024 * 1024))
        # 小文件仍传 Base64-MD5，但拿到 token 不代表内容已经上传。
        md5_arguments = (
            {"md5": b64encode(hashlib.md5(path.read_bytes()).digest()).decode()}
            if file_size < 1024 * 1024 else {}
        )
        raw = self.raw
        token = raw.upload_token(
            (name or "").strip() or path.name,
            file_size,
            None if (parent_id or "0") == "0" else parent_id,
            **md5_arguments,
        )
        validate(token, "upload_token")
        token_data = token.get("data") if isinstance(token, dict) else None
        task_id = token_data.get("taskId") if isinstance(token_data, dict) else None
        if not isinstance(task_id, str) or not task_id.strip():
            raise GuangYaWriteRejected("upload_token", code="invalid_response")

        can_flash = False
        if file_size >= 1024 * 1024:
            flash = raw.check_can_flash_upload(task_id, path)
            validate(flash, "upload_flash")
            # 实测可能只有 msg=success：检查成功，但未证明秒传，继续同任务 CDN。
            flash_data = flash.get("data", flash) if isinstance(flash, dict) else None
            if not isinstance(flash_data, dict) or (
                "canFlashUpload" not in flash_data
                and not (_read_success_acknowledged(flash) or _read_success_acknowledged(flash_data))
            ):
                raise GuangYaWriteRejected("upload_flash", code="invalid_response")
            can_flash = flash_data.get("canFlashUpload", False)
            if not isinstance(can_flash, bool):
                raise GuangYaWriteRejected("upload_flash", code="invalid_response")
        if not can_flash:
            etag = raw.cdn_upload(
                path, token_data,
                content_type="application/octet-stream", chunk_size=chunk_size,
            )
            if not isinstance(etag, str) or not etag.strip().strip('"'):
                raise GuangYaWriteRejected("upload_cdn", code="invalid_response")

        attempt = 0
        while True:
            response = raw.upload_info(task_id)
            if not isinstance(response, dict) or not response:
                raise GuangYaWriteRejected("upload", code="invalid_response")
            pending = response.get("msg") == "文件上传中"
            checked = dict(response)
            if pending:
                checked.pop("msg")
                # 147 仅在精确的处理中提示下豁免；其他错误及嵌套字段继续校验。
                if str(checked.get("code")) == "147":
                    checked.pop("code")
            validate(checked, "upload")
            if not pending or attempt == 3:
                return response
            sleep(2)
            attempt += 1

    # ===== 秒传 JSON =====
    def generate_gcid_json(
        self,
        source_dir_id: str,
        source_name: str = "",
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> dict:
        """递归导出带版本和完整性校验的 GCID 清单。"""
        from app.modules.gcid_manifest import export_manifest

        return export_manifest(self, source_dir_id, source_name=source_name, on_progress=on_progress)

    # ===== 离线下载 =====
    def add_offline_task(self, url: str, target_dir_id: str = "0",
                         task_type: str = "magnet", *,
                         can_proceed: Callable[[], bool] | None = None) -> dict:
        raw = self.raw
        if can_proceed is not None and not can_proceed():
            return {
                "ok": False, "task_ids": [], "batch_count": 0,
                "error": "操作已取消，未提交下载后端", "response": {},
            }
        result = _offline_create_result(raw.cloud_create_task(
            url=url, parent_id=None if target_dir_id == "0" else target_dir_id,
        ))
        if result["ok"]:
            logger.info("光鸭离线任务已创建 type=%s target=%s", task_type, target_dir_id)
        return {**result, "batch_count": int(result["ok"])}

    def add_offline_selection(self, url: str, target_dir_id: str,
                              file_indexes: list[int], *,
                              can_proceed: Callable[[], bool] | None = None) -> dict:
        """按光鸭接口上限分批创建带选集的离线任务。"""
        indexes: list[int] = []
        seen: set[int] = set()
        for value in file_indexes:
            if isinstance(value, bool):
                raise ValueError("文件索引必须为非负整数")

            if value < 0:
                raise ValueError("文件索引必须为非负整数")
            if value not in seen:
                seen.add(value)
                indexes.append(value)
        if not indexes:
            raise ValueError("至少选择一个文件")

        task_ids: list[str] = []
        responses: list[dict] = []
        completed_indexes: list[int] = []
        parent_id = "" if (target_dir_id or "0") == "0" else target_dir_id
        batch_count = (len(indexes) + 499) // 500
        error = ""
        outcome_unknown = False
        for offset in range(0, len(indexes), 500):
            batch_indexes = indexes[offset:offset + 500]
            try:
                raw = self.raw
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                outcome_unknown = True
                break
            # raw 可能阻塞刷新凭据；门禁之后直接使用本次取得的同一 raw。
            if can_proceed is not None and not can_proceed():
                error = "操作已取消，未提交下载后端"
                break
            try:
                created = _offline_create_result(raw.request(
                    OFFLINE_CREATE_TASK_URL,
                    method="POST",
                    json={
                        "fileIndexes": batch_indexes,
                        "url": url,
                        "parentId": parent_id,
                    },
                ))
                error, outcome_unknown = created["error"], created["outcome_unknown"]
                task_ids.extend(created["task_ids"])
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
                outcome_unknown = True
            if error:
                break
            responses.append(created["response"])
            completed_indexes.extend(batch_indexes)
        remaining_indexes = indexes[len(completed_indexes):]
        tracking_incomplete = not remaining_indexes and len(task_ids) != batch_count and batch_count > 1
        # 单批旧版接口可能只返回成功状态而不返回任务 ID，仍可由 URL/标题
        # 兼容跟踪；多批任务缺 ID 则无法证明全部批次完成，必须阻止自动整理。
        if tracking_incomplete:
            logger.error(
                "光鸭选集任务已创建但任务 ID 不完整: files=%s batches=%s ids=%s",
                len(indexes), batch_count, len(task_ids),
            )
            error = "光鸭任务已创建，但返回的任务 ID 不完整，已停止自动整理，请人工核验"
        elif not error:
            logger.info(f"光鸭选集任务已创建: {len(indexes)} 个文件 / {len(responses)} 批")
        result = {
            "ok": not error,
            "partial_success": bool(error and completed_indexes),
            "completed_batches": len(responses),
            "task_ids": task_ids,
            "completed_indexes": completed_indexes,
            "remaining_indexes": remaining_indexes,
            "failed_batch": len(responses) + 1 if remaining_indexes else None,
            "error": error,
            "selected_count": len(indexes),
            "batch_count": batch_count,
            "responses": responses,
        }
        if remaining_indexes:
            result["outcome_unknown"] = outcome_unknown
        else:
            result["tracking_incomplete"] = tracking_incomplete
        return result

    def list_offline_tasks(self) -> list[dict]:
        """完整读取并归一化光鸭离线任务。

        光鸭 SDK 的默认状态集合不含 ``2``，且默认只返回第一页；MediaFlux
        显式读取 0-5 全状态并分页去重，避免已离线完成任务长期显示“下载中”。
        """
        page_size = 50
        max_pages = 200
        status_filter = [0, 1, 2, 3, 4, 5]
        tasks: list[dict] = []
        seen_ids: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        progress = _ListingProgress("光鸭离线任务", IncompleteOfflineTaskListError)
        for page in range(max_pages):
            res = self._call_read(
                "list_offline_tasks",
                # 新接口忽略 page，需要沿服务端 cursor 翻页；没有 cursor 的旧响应保留页码协议。
                lambda page=page, cursor=progress.cursor: self.raw.request(
                    "https://api.guangyapan.com/nd.bizcloudcollection.s/v1/list_task",
                    method="POST",
                    json={"cursor": cursor, "pageSize": page_size, "status": status_filter},
                    timeout=15,
                ).json() if cursor else self.raw.cloud_task_list(
                    page=page, page_size=page_size, status=status_filter,
                ),
            )
            items = self._extract_list(res)
            page_keys: list[str] = []
            for position, item in enumerate(items):
                normalized = self._to_offline_task(item)
                identity = str(normalized.get("id") or "").strip()
                # 极少数上游响应缺 taskId；仍保留项目，但以页内稳定摘要防止
                # 同一错误页无限循环。
                key = identity or f"anonymous:{page}:{position}:{normalized.get('name', '')}"
                page_keys.append(identity or f"{position}:{normalized.get('name', '')}")
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                tasks.append(normalized)
            signature = tuple(page_keys)
            if signature and signature in seen_pages:
                raise IncompleteOfflineTaskListError("光鸭离线任务分页未推进，列表不完整")
            seen_pages.add(signature)
            if not progress.advance(res, count=len(items), seen=len(tasks), page_size=page_size, use_cursor=True):
                break
        else:
            raise IncompleteOfflineTaskListError(
                "光鸭离线任务达到安全分页上限，列表不完整"
            )
        return tasks

    def delete_offline_tasks(self, task_ids: list[str], *, cancel_check: Callable[[], None] | None = None) -> None:
        """删除明确的离线记录。v2 接口的 taskIds 仅指任务，文件操作走独立接口。"""
        if not task_ids or any(not isinstance(identity, str) or not identity.strip() for identity in task_ids):
            raise ValueError("至少指定一个光鸭离线任务 ID")
        raw = self.raw
        if cancel_check is not None:
            cancel_check()
        response = raw.request(
            OFFLINE_DELETE_TASK_URL, method="POST", json={"taskIds": task_ids}, timeout=15,
        ).json()
        _validate_write_response(response, operation="offline_task_delete")
        if not isinstance(response, dict) or not _read_success_acknowledged(response):
            raise RuntimeError("光鸭离线记录删除未返回明确受理回执")

    @staticmethod
    def _to_offline_task(raw: dict) -> dict:
        """兼容光鸭不同版本的任务字段命名。"""
        if not isinstance(raw, dict):
            return {"id": "", "name": str(raw), "raw": raw}
        task_id = guangya_offline_record_id(raw) or raw.get("resId") or ""
        name = (raw.get("name") or raw.get("taskName") or raw.get("fileName")
                or raw.get("title") or raw.get("url") or "未命名任务")
        status = raw.get("status") if raw.get("status") is not None else raw.get("state")
        normalized_status = str(status).strip().lower()
        percent_only = raw.get("progress") is None and raw.get("process") is None
        progress = raw.get("progress")
        if progress is None:
            progress = raw.get("process") if raw.get("process") is not None else raw.get("percent", 0)
        try:
            progress = float(progress or 0)
            if percent_only or progress > 1:
                progress /= 100
        except (TypeError, ValueError):
            progress = 0.0
        task_state = guangya_offline_task_state(status)
        completed = task_state == "completed"
        error_code = ""
        error = ""
        if task_state in {"failed", "manual_review"}:
            error_code = redact_sensitive_text(str(raw.get("errCode") or raw.get("errorCode") or ""))[:40]
            reason = redact_sensitive_text(str(raw.get("errMsg") or raw.get("errorMsg") or ""))
            reason = re.sub(r"(?:https?://|magnet:\?)[^\s<>]+", "[地址已脱敏]", reason)[:500]
            error = f"光鸭错误 {error_code}" if error_code else ""
            error = "：".join(part for part in (error, reason) if part)
        size = raw.get("size") or raw.get("totalSize") or raw.get("fileSize") or 0
        downloaded = raw.get("downloaded") or raw.get("completedSize") or raw.get("doneSize") or 0
        speed = raw.get("speed") or raw.get("downloadSpeed") or raw.get("dlspeed") or 0
        size = _to_int(size)
        downloaded = _to_int(downloaded)
        if completed:
            progress = 1.0
            if not downloaded:
                downloaded = size
        return {
            "id": str(task_id),
            "name": str(name),
            "status": status if status is not None else "unknown",
            "status_label": ("等待中" if normalized_status == "0" else {
                "completed": "已完成", "failed": "失败",
                "manual_review": "部分完成，需核验", "downloading": "下载中",
            }[task_state]),
            "status_kind": "done" if completed else "failed" if task_state in {"failed", "manual_review"} else "running",
            "error_code": error_code,
            "error": error,
            "progress": max(0.0, min(progress, 1.0)),
            "size": size,
            "downloaded": downloaded,
            "speed": _to_int(speed),
            "target_dir": str(raw.get("parentId") or raw.get("parentID") or raw.get("savePath") or ""),
            "created_at": str(raw.get("createTime") or raw.get("createdAt") or raw.get("time") or ""),
            "raw": raw,
        }

    def resolve_url(self, url: str) -> dict:
        """解析 HTTP/磁力/ed2k 链接元数据，不创建离线任务。"""
        res = self._call_read(
            "resolve_url", lambda: self.raw.cloud_resolve_url(url)
        )
        return res if isinstance(res, dict) else {"raw": str(res)}

    def resolve_torrent(self, torrent_data: bytes) -> dict:
        """上传并解析 BT 种子元数据，不创建离线任务。"""
        if not isinstance(torrent_data, bytes) or not torrent_data:
            raise ValueError("种子文件为空")
        res = self._call_read(
            "resolve_torrent",
            lambda: self.raw.cloud_resolve_torrent(torrent_data),
        )
        return res if isinstance(res, dict) else {"raw": str(res)}

    @staticmethod
    def normalize_offline_files(response: dict) -> list[dict]:
        """把不同 resolve_res 响应归一化为 index/name/size/excluded。"""
        output: list[dict] = []
        single_file = single_bt_root_file(response)
        if single_file is not None:
            output.append(single_file)
        _collect_offline_files(response, output, set())
        result: list[dict] = []
        seen: set[int] = set()
        for item in output:
            index = item["index"]
            if index is None:
                raise ValueError("解析结果包含文件索引缺失，已阻止提交不完整清单")
            if index in seen:
                raise ValueError(f"解析结果包含重复文件索引: {index}")
            seen.add(index)
            result.append(item)
        return result

    # ===== 直链（STRM 302 反代用）=====
    def playback_file_version(self, file_id: str, *, timeout: float) -> tuple[str, int] | None:
        """当次核对原画对象的版本与已知大小，供 HEAD 计算范围。"""
        file = self._file_detail_entry(file_id, deadline=monotonic() + max(0.001, timeout))
        if file and file.file_id == file_id and not file.is_dir and file.etag and file.size > 0:
            return file.etag, file.size
        return None

    def _request_playback_resource(self, endpoint: str, payload: dict, *, deadline: float) -> dict:
        raw = self.raw
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("光鸭播放资源读取超时")
        return raw.request(
            f"https://api.guangyapan.com/{endpoint}", method="POST", json=payload, timeout=remaining,
        ).json()

    def playback_info(
        self, file_id: str, *, quality: str | None = None, timeout: float = 8.0,
    ) -> dict:
        """枚举现有画质，或解析其中一档；不发起云端转码，不持久化播放地址。

        枚举与选档共用文件详情作为资源归属依据。解析时重新读取，避免拿其它
        文件的 gcid 换取直链；整个详情 + 取流过程共用一个只读截止时间。
        """
        deadline = monotonic() + max(0.001, float(timeout))

        def read(endpoint: str, payload: dict, operation: str) -> dict:
            def fetch():
                return self._request_playback_resource(endpoint, payload, deadline=deadline)

            try:
                result = self._call_read(operation, fetch, deadline=deadline, refresh_unauthorized=True)
            except Exception as exc:
                if self._is_timeout_error(exc):
                    raise TimeoutError("光鸭画质读取超时") from exc
                raise
            _validate_read_response(result)
            data = result.get("data")
            if not isinstance(data, dict):
                raise TypeError("光鸭播放响应不完整")
            return data

        detail = self._read_file_detail(file_id, deadline=deadline, refresh_unauthorized=True).get("data")
        if not isinstance(detail, dict):
            raise TypeError("光鸭播放响应不完整")
        file = detail.get("fileInfo")
        if not isinstance(file, dict) or str(file.get("fileId") or "") != file_id:
            raise RuntimeError("光鸭播放文件详情不完整")
        resources = detail.get("videoResource") or []
        if not isinstance(resources, list):
            raise TypeError("光鸭画质列表不完整")
        variants = [_video_variant("", {}, original=True, filename=str(file.get("fileName") or ""))]
        seen = {"original"}
        for resource in resources:
            if not isinstance(resource, dict):
                raise TypeError("光鸭画质条目不完整")
            gcid = str(resource.get("gcid") or "")
            info = resource.get("info") or {}
            if not gcid or not isinstance(info, dict):
                continue
            original = gcid == str(file.get("gcid") or "")
            variant = _video_variant(gcid, info, original=original, filename=str(file.get("fileName") or ""))
            if original:
                variants[0] = variant
            elif (gcid not in seen and variant["width"] and variant["height"]
                  and variant["mime_type"] != "application/octet-stream"):
                # 不把未生成的视频资源、音频或未知传输格式当作可选画质。
                variants.append(variant)
                seen.add(gcid)
        if quality is None:
            return {"variants": variants}
        selected = next((item for item in variants if item["id"] == quality), None)
        if selected is None:
            raise FileNotFoundError("所选画质不属于该文件或已不可用，请刷新画质列表")
        if selected["original"]:
            data = read("nd.bizuserres.s/v1/get_res_download_url", {"fileId": file_id}, "get_download_url")
        else:
            data = read("userres/v1/file/get_vod_download_url", {"fileId": file_id, "gcid": quality}, "get_vod_download_url")
        url = str(data.get("signedURL") or "")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise RuntimeError("光鸭未返回有效播放地址")
        return {"variant": selected, "url": url, "expires_in": _to_int(data.get("urlDuration")) or None}

    def get_download_url(
        self,
        file_id: str,
        *,
        timeout: float | None = None,
        raise_timeout: bool = False,
        refresh_unauthorized: bool | None = None,
    ) -> Optional[str]:
        # 实测返回 {"msg":"success","data":{"signedURL":"https://...","urlDuration":21600,...}}
        deadline = None
        if timeout is not None:
            deadline = monotonic() + max(0.001, float(timeout))

        def fetch():
            if deadline is not None and monotonic() >= deadline:
                raise httpx.TimeoutException("get_download_url exceeded its deadline")
            # 有无预算共用 freshness；锁等待和刷新均消耗入口处建立的预算。
            raw = self.raw
            options = {}
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise httpx.TimeoutException("get_download_url exceeded its deadline")
                options["timeout"] = remaining
            result = raw.request(
                "https://api.guangyapan.com/nd.bizuserres.s/v1/get_res_download_url",
                method="POST",
                json={"fileId": file_id},
                **options,
            ).json()
            if deadline is not None and monotonic() >= deadline:
                raise httpx.TimeoutException("get_download_url exceeded its deadline")
            return result

        try:
            res = self._call_read(
                "get_download_url", fetch, deadline=deadline, refresh_unauthorized=refresh_unauthorized
            )
            if isinstance(res, dict):
                data = res.get("data") or {}
                if isinstance(data, dict):
                    return data.get("signedURL") or data.get("download_url") or data.get("url") or ""
                return res.get("signedURL") or res.get("download_url") or res.get("url") or ""
            return str(res) if res else None
        except Exception as exc:
            log_throttled(
                logger,
                logging.ERROR,
                f"guangya-download-url:{type(exc).__name__}",
                "光鸭获取直链失败 type=%s",
                type(exc).__name__,
            )
            if raise_timeout and self._is_timeout_error(exc):
                raise TimeoutError("光鸭获取媒体直链超时") from exc
            if (refresh_unauthorized and is_guangya_unauthorized(exc)) or (
                _propagate_download_url_failures.get() and is_guangya_read_retryable(exc)
            ):
                raise
            return None

    # ===== 工具 =====
    @staticmethod
    def _extract_share_token(response) -> str:
        if isinstance(response, str):
            return response
        if not isinstance(response, dict):
            return ""
        data = response.get("data")
        if isinstance(data, str):
            return data
        if isinstance(data, dict):
            return str(data.get("accessToken") or data.get("access_token") or data.get("token") or "")
        return str(response.get("accessToken") or response.get("access_token") or response.get("token") or "")

    @staticmethod
    def _extract_message(response) -> str:
        if not isinstance(response, dict):
            return ""
        data = response.get("data")
        detail = data.get("message") if isinstance(data, dict) else ""
        return str(response.get("message") or response.get("msg") or response.get("error") or detail or "")

    @staticmethod
    def _to_share_file(raw: dict) -> dict:
        if not isinstance(raw, dict):
            return {"id": "", "name": str(raw), "is_dir": False, "size": 0}
        file_id = raw.get("fileId") or raw.get("resID") or raw.get("file_id") or raw.get("id") or ""
        name = raw.get("fileName") or raw.get("resName") or raw.get("name") or "未命名"
        resource_type = raw.get("resType") if raw.get("resType") is not None else raw.get("fileType")
        is_dir = resource_type in (2, "2", "folder", "dir") or bool(raw.get("isDir"))
        size = raw.get("fileSize") or raw.get("size") or raw.get("resSize") or 0
        return {"id": str(file_id), "name": str(name), "is_dir": is_dir, "size": _to_int(size)}

    @staticmethod
    def _extract_list(res) -> list[dict]:
        """区分真实空列表与失败/未知结构，统一嵌套字段的解析规则。"""
        _validate_read_response(res)
        if isinstance(res, list):
            items = res
        else:
            keys = ("file_list", "fileList", "files", "list", "res_list", "data")
            containers = [res]
            items = None
            for container in containers:
                for key in keys:
                    if key not in container:
                        continue
                    value = container[key]
                    if isinstance(value, list):
                        items = value
                        break
                    if isinstance(value, dict) and len(containers) < 8:
                        containers.append(value)
                if items is not None:
                    break
            if items is None:
                # 官网自有分享为空时实测返回 {msg:"success",data:{}}。
                data = res.get("data")
                if isinstance(data, dict) and _read_success_acknowledged(res):
                    # 离线游标末页实测省略 list/hasMore，只保留 total、cursor、statusCounts。
                    # 是否真的到末尾仍由分页器核对累计数量；不能仅凭空页宣称读完。
                    if not data or set(data) <= {"total", "cursor", "hasMore", "statusCounts"}:
                        return []
                raise RuntimeError("光鸭列表响应不完整，无法确认列表为空")
        if any(not isinstance(item, dict) for item in items):
            raise RuntimeError("光鸭列表包含无效对象，无法确认完整快照")
        return items

    @staticmethod
    def _parse_share(share_url: str) -> tuple[str, str]:
        """从分享链接解析 share_id 与提取码。"""
        parsed = urlparse(share_url)
        qs = parse_qs(parsed.query)
        code = qs.get("code", [""])[0] or qs.get("pwd", [""])[0] or qs.get("p", [""])[0]
        # 路径中取 share_id（如 /s/xxxxx 或 /share/xxxxx）
        path = unquote(parsed.path)
        m = re.search(
            r"/(?:s|share)/([A-Za-z0-9][A-Za-z0-9_-]*)(?:/|$)",
            path,
            re.IGNORECASE,
        )
        share_id = m.group(1) if m else path.strip("/").split("/")[-1]
        return share_id, code
