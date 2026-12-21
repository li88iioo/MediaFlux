"""光鸭设备授权。Web 和 Telegram 分别绑定发起人，只有首个有效授权可以替换凭据。"""
from __future__ import annotations

import hashlib
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from secrets import token_urlsafe
from time import monotonic

import httpx
import segno

from app.clients.guangya import (
    GuangYaClient,
    GuangYaDeviceCode,
    GuangYaDeviceGrant,
    close_guangya_client,
    read_guangya_credential_generation,
)
from app.logger import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, repr=False)
class QRLogin:
    login_id: str
    png: bytes
    expires_in: int
    interval: int


@dataclass(repr=False)
class _Attempt:
    generation: int
    deadline: float
    login_id: str = field(default_factory=lambda: token_urlsafe(20))
    code: GuangYaDeviceCode | None = None
    status: str = "starting"
    interval: int = 2
    next_poll: float = 0
    busy: bool = False

    def finish(self, status: str) -> dict:
        self.code = None
        self.busy = False
        self.status = status
        return _result(status)

    def terminal(self, owner: str) -> dict | None:
        if _attempts.get(owner) is not self:
            return _result("stale")
        if self.status != "waiting":
            return _result(self.status)
        if monotonic() >= self.deadline:
            return self.finish("expired")
        return None

    def waiting(self) -> dict:
        return _result("waiting", math.ceil(self.deadline - monotonic()), self.interval)


def _result(status: str, remaining: int = 0, interval: int = 0) -> dict:
    return {"status": status, "expires_in": max(0, remaining), "interval": interval}


# 只有交换授权的短时状态留在内存。重启后原登录码自动失效，不恢复轮询。
_attempts: dict[str, _Attempt] = {}
_lock = threading.Lock()


def web_owner(csrf_token: str) -> str:
    return "web:" + hashlib.sha256(csrf_token.encode()).hexdigest()


def forget_web_session(csrf_token: str) -> None:
    """另一标签页退出控制台时，阻止已在途的扫码授权换入账号。"""
    with _lock:
        _attempts.pop(web_owner(csrf_token), None)


def clear_signed_url_caches() -> None:
    from app.modules.media_proxy import clear_signed_url_cache

    clear_signed_url_cache()


def start(owner: str) -> QRLogin:
    if not owner:
        raise ValueError("缺少登录会话")
    now = monotonic()
    attempt = _Attempt(read_guangya_credential_generation(), now + 30)
    with _lock:
        for key in [key for key, entry in _attempts.items() if entry.deadline <= now]:
            del _attempts[key]
        previous = _attempts.get(owner)
        if previous and previous.status == "starting":
            raise RuntimeError("正在申请光鸭授权码")
        _attempts[owner] = attempt
    try:
        code = GuangYaClient.request_device_code()
        image = BytesIO()
        segno.make(code.uri, micro=False, error="m").save(image, kind="png", border=4, scale=8)
        with _lock:
            attempt.deadline = now + code.expires_in
            seconds = int(attempt.deadline - monotonic())
            if _attempts.get(owner) is not attempt or seconds <= 0:
                raise RuntimeError("光鸭授权码已失效")
            attempt.code = code
            attempt.interval = code.interval
            attempt.next_poll = monotonic() + code.interval
            attempt.status = "waiting"
            return QRLogin(attempt.login_id, image.getvalue(), seconds, code.interval)
    except Exception:
        with _lock:
            if _attempts.get(owner) is attempt:
                del _attempts[owner]
        raise


def cancel(owner: str, login_id: str) -> dict:
    with _lock:
        entry = _attempts.get(owner)
        if not entry or entry.login_id != login_id:
            return _result("stale")
        return entry.terminal(owner) or entry.finish("cancelled")


def _commit(owner: str, entry: _Attempt, grant: GuangYaDeviceGrant, authorized: Callable[[], bool]) -> dict:
    def still_valid() -> bool:
        return authorized() and monotonic() < entry.deadline

    # 加载当前账号时可能等候另一请求续签，此时应允许换码和取消。
    client = None
    try:
        client = GuangYaClient()
        with _lock:
            if terminal := entry.terminal(owner):
                return terminal
            if not client.install_device_login(grant, entry.generation, still_valid):
                return entry.finish("stale")
            entry.finish("completed")
        clear_signed_url_caches()
        return _result("completed")
    except Exception as exc:
        logger.error("光鸭扫码登录收尾失败 type=%s", type(exc).__name__)
        with _lock:
            return entry.terminal(owner) or entry.finish("failed")
    finally:
        close_guangya_client(client)


def poll(owner: str, login_id: str, *, authorized: Callable[[], bool]) -> dict:
    """由通道驱动轮询。云端请求期间不持锁，取消或换码后丢弃迟到的授权。"""
    with _lock:
        entry = _attempts.get(owner)
        if not entry or entry.login_id != login_id:
            return _result("stale")
        if terminal := entry.terminal(owner):
            return terminal
        if entry.busy or monotonic() < entry.next_poll or entry.code is None:
            return entry.waiting()
        code = entry.code
        entry.busy = True

    try:
        if not authorized() or read_guangya_credential_generation() != entry.generation:
            outcome = "stale"
        else:
            outcome = GuangYaClient.poll_device_code(code)
    except httpx.TransportError:
        outcome = "waiting"
    except Exception as exc:
        logger.warning("光鸭扫码授权检查失败 type=%s", type(exc).__name__)
        outcome = "failed"

    if isinstance(outcome, GuangYaDeviceGrant):
        return _commit(owner, entry, outcome, authorized)
    with _lock:
        entry.busy = False
        if terminal := entry.terminal(owner):
            return terminal
        if outcome == "slow_down":
            entry.interval += 5
        elif outcome != "waiting":
            return entry.finish(outcome)
        entry.next_poll = monotonic() + entry.interval
        return entry.waiting()
