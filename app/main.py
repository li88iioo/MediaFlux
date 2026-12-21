"""FastAPI 应用工厂与 ASGI 启动入口。"""
from __future__ import annotations

import asyncio
import atexit
import hmac
import os
import re
import secrets
import threading
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import config, database
from app.logger import get_logger
from app.modules import first_run, web_secret
from app.modules.gcid_exports import GCIDExports
from app.security import SAFE_METHODS
from app.web import APP_DIR, is_web_authenticated, render_template

logger = get_logger(__name__)


_AGENT_REQUEST_BODY_LIMIT = 64 * 1024
_AGENT_TORRENT_UPLOAD_PATH = re.compile(r"/api/agent/sessions/[A-Za-z0-9_-]{16,64}/torrent")
_STATIC_COMPRESSIBLE_SUFFIXES = (".css", ".js", ".svg")
_STATIC_CACHE_CONTROL = "public, max-age=3600, must-revalidate"


def _append_vary(headers, value: str) -> None:
    current = headers.get("vary", "")
    values = [item.strip() for item in current.split(",") if item.strip()]
    if value.lower() not in {item.lower() for item in values}:
        values.append(value)
    headers["vary"] = ", ".join(values)


class CachedStaticFiles(StaticFiles):
    """为静态资源补充浏览器缓存策略，同时保留 Starlette 的 ETag/Range 行为。"""

    def file_response(self, full_path, stat_result, scope, status_code: int = 200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = _STATIC_CACHE_CONTROL
        return response


class StaticTextGZipMiddleware:
    """只压缩文本静态资源，避免干扰 API、媒体流与 Range 请求。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.gzip_app = GZipMiddleware(app, minimum_size=512, compresslevel=6)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_vary(message: Message) -> None:
            if message["type"] == "http.response.start":
                _append_vary(MutableHeaders(scope=message), "Accept-Encoding")
            await send(message)

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "").lower()
        has_range = any(key.lower() == b"range" for key, _ in scope.get("headers", []))
        if method == "GET" and not has_range and path.endswith(_STATIC_COMPRESSIBLE_SUFFIXES):
            await self.gzip_app(scope, receive, send_with_vary)
            return
        await self.app(scope, receive, send_with_vary)


class AgentBodyLimitMiddleware:
    """在 FastAPI 解析前限制 Agent 写请求的真实请求体大小。"""

    def __init__(self, app: ASGIApp, *, max_bytes: int = _AGENT_REQUEST_BODY_LIMIT) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        if (
            scope["type"] != "http"
            or not path.startswith("/api/agent/")
            or method in SAFE_METHODS
            or (method == "POST" and _AGENT_TORRENT_UPLOAD_PATH.fullmatch(path))
        ):
            await self.app(scope, receive, send)
            return

        raw_lengths = [
            value.strip()
            for key, value in scope.get("headers", [])
            if key.lower() == b"content-length"
        ]
        if len(set(raw_lengths)) > 1:
            await self._reject_invalid_length(scope, receive, send)
            return
        raw_length = raw_lengths[0] if raw_lengths else b""
        declared_length: int | None = None
        if raw_length:
            if not raw_length.isdigit():
                await self._reject_invalid_length(scope, receive, send)
                return
            declared_length = int(raw_length)
            if declared_length > self.max_bytes:
                await self._reject_too_large(scope, receive, send)
                return

        buffered: list[Message] = []
        total = 0
        while True:
            message = await receive()
            buffered.append(message)
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    await self._reject_too_large(scope, receive, send)
                    return
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                break

        if declared_length is not None and total != declared_length:
            await self._reject_invalid_length(scope, receive, send)
            return

        cursor = 0

        async def replay_receive() -> Message:
            nonlocal cursor
            if cursor < len(buffered):
                message = buffered[cursor]
                cursor += 1
                return message
            return await receive()

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _reject_too_large(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"error": "request body too large"}, status_code=413)
        await response(scope, receive, send)

    @staticmethod
    async def _reject_invalid_length(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"error": "invalid request body length"}, status_code=400)
        await response(scope, receive, send)


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if (
            request.method not in SAFE_METHODS
            and request.url.path.startswith("/api/")
            and not is_web_authenticated(request)
        ):
            return self._headers(
                request, JSONResponse({"error": "unauthorized"}, status_code=401)
            )
        if request.url.path not in {"/setup", "/login", "/healthz", "/readyz"} and not request.url.path.startswith("/static/"):
            initializing = first_run.needs_initialization()
            not_ready = getattr(request.app.state, "activate_runtime", None) is not None and not request.app.state.ready
            if (initializing or not_ready) and any(
                route.matches(request.scope)[0] is Match.FULL for route in request.app.router.routes
            ):
                # 旧会话也不能越过首装/启动边界；不存在的路由仍交给框架返回404。
                if initializing and not request.url.path.startswith("/api/"):
                    return self._headers(request, RedirectResponse("/setup", status_code=302))
                return self._headers(request, JSONResponse({"error": "service not ready"}, status_code=503))
        if request.method not in SAFE_METHODS:
            if request.url.path == "/login":
                from app.modules.first_run import needs_initialization

                if needs_initialization():
                    return self._headers(
                        request,
                        RedirectResponse("/setup", status_code=302),
                    )
            expected = str(request.session.get("csrf_token") or "")
            supplied = (request.headers.get("X-CSRF-Token") or "")
            if (
                not supplied
                and not request.url.path.startswith("/api/agent/")
                and request.headers.get("content-type", "").startswith(
                    "application/x-www-form-urlencoded"
                )
            ):
                body = await request.body()
                values = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
                supplied = (values.get("csrf_token") or [""])[0]
            if not (expected and supplied and hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))):
                if request.url.path == "/login":
                    from app.modules.login_wallpaper import get_login_wallpaper

                    request.session.clear()
                    response = render_template(
                        request,
                        "login.html",
                        status_code=403,
                        error="登录会话已刷新，请重新输入凭证",
                        login_wallpaper=get_login_wallpaper(allow_refresh=False),
                        setup_mode=False,
                    )
                elif request.url.path == "/setup":
                    from app.routes.auth import render_setup

                    request.session.clear()
                    response = render_setup(
                        request,
                        status_code=403,
                        error="初始化会话已刷新，请重新提交表单",
                    )
                elif request.url.path.startswith("/api/"):
                    response = JSONResponse({"error": "CSRF token invalid"}, status_code=403)
                else:
                    response = PlainTextResponse("CSRF token invalid", status_code=403)
                return self._headers(request, response)
        response = await call_next(request)
        # 写请求可能改密；只在这些响应复核，公共只读资源不能因读取会话失去共享缓存。
        if request.method not in SAFE_METHODS:
            is_web_authenticated(request)
        return self._headers(request, response)

    @staticmethod
    def _headers(request: Request, response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://image.tmdb.org; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        content_type = str(response.headers.get("content-type") or "").lower()
        content_disposition = str(
            response.headers.get("content-disposition") or ""
        ).lower()
        dynamic_html = (
            content_type.startswith("text/html")
            and "attachment" not in content_disposition
        )
        if request.url.path.startswith("/api/") or dynamic_html:
            # 登录、首次初始化和已认证页面都携带会话/CSRF 动态状态，禁止浏览器
            # 或中间代理缓存后回放旧表单；静态资源仍沿用 StaticFiles 的缓存策略。
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def _secret_key() -> str:
    try:
        return web_secret.get_web_secret()
    except web_secret.WebSecretUnavailable as exc:
        raise RuntimeError("生产模式必须配置 WEB_SECRET_KEY") from exc


def _validate_runtime_storage(path: Path, *, needs_initialization: bool) -> bool:
    """在配置锁内只读校验已有安装，返回是否存在已核验的运行时授权。"""
    from app.agent.feature_gate import (
        RUNTIME_FENCE_KEY,
        RuntimeFenceError,
        read_runtime_fence,
        verify_startup_runtime_fence,
    )

    if not path.is_file():
        raise RuntimeFenceError("runtime_database_unavailable")
    if needs_initialization:
        raise RuntimeFenceError("existing_runtime_requires_controlled_config_recovery")
    with database.readonly_connection(path) as conn:
        if not database.has_mediaflux_history(conn):
            raise RuntimeFenceError("runtime_database_schema_unrecognized")
        settings_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
        ).fetchone()
        if not settings_table or not conn.execute(
            "SELECT 1 FROM settings_kv WHERE key=?", (RUNTIME_FENCE_KEY,)
        ).fetchone():
            return False
        if not os.path.lexists(config.ENV_FILE):
            raise RuntimeFenceError("runtime_configuration_unavailable")
        verify_startup_runtime_fence(read_runtime_fence(conn), config.capture_runtime_config_snapshot())
        return True


def _initialize_runtime_storage(*, established: bool) -> None:
    """在持有生命周期与配置锁并完成校验后，迁移库并恢复中断任务。"""
    from app.agent.feature_gate import initialize_runtime_fence

    database.init_db(default_notification_chat_id=config.get("TG_CHAT_ID").strip())
    if not established:
        # 仅用部署环境变量的旧安装也需要一个文件快照来建立运行时授权。
        payload, _ = config.read_env_snapshot(config.ENV_FILE)
        if payload is None:
            config.write_env_file(config.ENV_FILE, {}, replace=False)
    initialize_runtime_fence()


def start_background_services() -> None:
    """启动进程内后台服务；重复调用安全。"""
    from app.modules.agent_download_verification_scheduler import (
        get_download_library_verification_scheduler,
    )
    from app.modules.agent_jobs_scheduler import get_agent_jobs_scheduler
    from app.modules.agent_library_patrol_scheduler import (
        get_agent_library_patrol_scheduler,
    )
    from app.modules.agent_runtime import resume_agent_runtime
    from app.modules.download_tracker import get_download_tracker
    from app.modules.local_media_scheduler import get_local_media_scheduler
    from app.modules.media_refresh_coordinator import get_media_refresh_coordinator
    from app.modules.media_subscription_scheduler import (
        get_media_subscription_scheduler,
    )
    from app.modules.organize_confirmations import start_confirmation_dispatcher
    from app.modules.organize_scheduler import get_organize_scheduler
    from app.modules.organize_tasks import get_organize_manager
    from app.modules.rss_scheduler import get_rss_scheduler
    from app.modules.scheduler import get_scheduler
    from app.modules.telegram_notification_center import (
        start_telegram_notification_dispatcher,
    )

    resume_agent_runtime()
    get_media_refresh_coordinator().start()
    get_organize_manager().resume()
    # 统一通知 outbox 必须先于所有可能产生主动通知的消费者启动。
    start_telegram_notification_dispatcher()
    start_confirmation_dispatcher()
    get_scheduler().start()
    get_rss_scheduler().start()
    get_media_subscription_scheduler().start()
    get_organize_scheduler().start()
    get_local_media_scheduler().start()
    get_download_tracker().start()
    from app.agent.feature_gate import is_agent_enabled

    if is_agent_enabled():
        get_download_library_verification_scheduler().start()
        get_agent_library_patrol_scheduler().start()
        get_agent_jobs_scheduler().start()
    if config.get("TG_BOT_TOKEN", "").strip() and config.get("TG_CHAT_ID", "").strip():
        from app.bot import start_bot

        start_bot()


def stop_background_services() -> bool:
    """停止任务生产者，再等待写任务在安全边界结束。"""
    subscription_workers_stopped = True
    rss_workers_stopped = True
    bot_workers_stopped = True
    download_tracker_stopped = True
    agent_runtime_stopped = True
    agent_jobs_stopped = True
    agent_patrol_stopped = True
    agent_verification_stopped = True
    organize_scheduler_stopped = True
    local_media_scheduler_stopped = True
    confirmation_dispatcher_stopped = True
    notification_dispatcher_stopped = True
    organize_drained = True
    strm_workers_stopped = True
    media_refresh_stopped = True
    # 先关闭整理准入，避免迟到的 TG 回调或调度器在关机窗口提交新任务。
    from app.modules.organize_tasks import get_organize_manager

    organize_manager = get_organize_manager()
    organize_manager.begin_shutdown()
    try:
        from app.modules.agent_runtime import shutdown_agent_runtime

        agent_runtime_stopped = shutdown_agent_runtime()
        if not agent_runtime_stopped:
            logger.warning("Agent 运行时协调线程未在关机窗口内退出")
    except Exception as exc:
        agent_runtime_stopped = False
        logger.warning("停止 Agent 运行时协调线程失败 type=%s", type(exc).__name__)

    # 再关闭会产生新任务的入口和轮询器。
    try:
        from app.bot import stop_bot

        bot_workers_stopped = stop_bot()
        if not bot_workers_stopped:
            logger.warning("停止 TG Bot 超时，保留依赖运行时直到进程退出")
    except Exception as exc:
        bot_workers_stopped = False
        logger.warning("停止 TG Bot 失败 type=%s", type(exc).__name__)
    try:
        from app.modules.agent_jobs_scheduler import get_agent_jobs_scheduler

        agent_jobs_stopped = get_agent_jobs_scheduler().stop()
    except Exception as exc:
        agent_jobs_stopped = False
        logger.warning("停止 Agent 持久化长任务调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.agent_library_patrol_scheduler import (
            get_agent_library_patrol_scheduler,
        )

        agent_patrol_stopped = get_agent_library_patrol_scheduler().stop()
    except Exception as exc:
        agent_patrol_stopped = False
        logger.warning("停止 Agent 全库缺集巡检调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.agent_download_verification_scheduler import (
            get_download_library_verification_scheduler,
        )

        agent_verification_stopped = get_download_library_verification_scheduler().stop()
    except Exception as exc:
        agent_verification_stopped = False
        logger.warning("停止 Agent 下载后媒体库复核调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.download_tracker import get_download_tracker

        download_tracker_stopped = get_download_tracker().stop()
        if not download_tracker_stopped:
            logger.warning("停止下载跟踪器超时，保留依赖运行时直到进程退出")
    except Exception as exc:
        download_tracker_stopped = False
        logger.warning("停止下载跟踪器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.rss_scheduler import get_rss_scheduler

        rss_workers_stopped = get_rss_scheduler().stop()
        if not rss_workers_stopped:
            logger.warning("停止 RSS 调度器超时，保留依赖运行时直到进程退出")
    except Exception as exc:
        rss_workers_stopped = False
        logger.warning("停止 RSS 调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.media_subscription_scheduler import (
            get_media_subscription_scheduler,
        )

        subscription_workers_stopped = get_media_subscription_scheduler().stop()
    except Exception as exc:
        subscription_workers_stopped = False
        logger.warning("停止媒体订阅调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.organize_scheduler import get_organize_scheduler

        organize_scheduler_stopped = get_organize_scheduler().stop()
    except Exception as exc:
        organize_scheduler_stopped = False
        logger.warning("停止网盘整理调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.local_media_scheduler import get_local_media_scheduler

        local_media_scheduler_stopped = get_local_media_scheduler().shutdown()
    except Exception as exc:
        local_media_scheduler_stopped = False
        logger.warning("停止本地媒体调度器失败 type=%s", type(exc).__name__)

    # 停止 Telegram 候选队列消费者，保留 queued 项供下次启动恢复。
    try:
        from app.modules.organize_confirmations import stop_confirmation_dispatcher

        confirmation_dispatcher_stopped = stop_confirmation_dispatcher()
    except Exception as exc:
        confirmation_dispatcher_stopped = False
        logger.warning("停止 Telegram 整理确认队列失败 type=%s", type(exc).__name__)

    # 整理完成时可能排队触发 STRM，因此先收敛整理，再停止 STRM。
    try:
        organize_drained = organize_manager.shutdown(timeout=30.0)
        if not organize_drained:
            logger.warning("停止网盘整理任务超时，保留依赖运行时直到进程退出")
    except Exception as exc:
        organize_drained = False
        logger.warning("停止网盘整理任务失败 type=%s", type(exc).__name__)
    try:
        from app.modules.scheduler import get_scheduler

        strm_workers_stopped = get_scheduler().stop()
        if not strm_workers_stopped:
            logger.warning("停止 STRM 调度器超时，保留依赖运行时直到进程退出")
    except Exception as exc:
        strm_workers_stopped = False
        logger.warning("停止 STRM 调度器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.media_refresh_coordinator import get_media_refresh_coordinator

        media_refresh_stopped = get_media_refresh_coordinator().stop()
        if not media_refresh_stopped:
            logger.warning("停止媒体库刷新合并器超时，持久队列将在下次启动恢复")
    except Exception as exc:
        media_refresh_stopped = False
        logger.warning("停止媒体库刷新合并器失败 type=%s", type(exc).__name__)
    try:
        from app.modules.telegram_notification_center import (
            stop_telegram_notification_dispatcher,
        )

        notification_dispatcher_stopped = stop_telegram_notification_dispatcher(timeout=3.0)
        if not notification_dispatcher_stopped:
            logger.warning("停止 Telegram 通知中心超时，待投递记录将在下次启动恢复")
    except Exception as exc:
        notification_dispatcher_stopped = False
        logger.warning("停止 Telegram 通知中心失败 type=%s", type(exc).__name__)

    return all((
        bot_workers_stopped,
        download_tracker_stopped,
        rss_workers_stopped,
        subscription_workers_stopped,
        agent_runtime_stopped,
        agent_jobs_stopped,
        agent_patrol_stopped,
        agent_verification_stopped,
        organize_scheduler_stopped,
        local_media_scheduler_stopped,
        confirmation_dispatcher_stopped,
        notification_dispatcher_stopped,
        organize_drained,
        strm_workers_stopped,
        media_refresh_stopped,
    ))


def create_app(*, start_background: bool = False) -> FastAPI:
    # 恢复事务可能回滚 user.env。必须在首次读取配置、首启状态和会话密钥前
    # 完成恢复，否则本进程会拿着恢复前后的混合快照运行到下一次重启。
    from app.modules.backup import recover_pending_restore, runtime_lifecycle_guard

    startup_guard = ExitStack()
    startup_guard_state_lock = threading.Lock()
    startup_guard_released = not start_background
    startup_guard_writers_stopped = True
    startup_guard_atexit_registered = False

    def release_startup_guard() -> None:
        nonlocal startup_guard_released, startup_guard_atexit_registered
        with startup_guard_state_lock:
            if startup_guard_released or not startup_guard_writers_stopped:
                return
            startup_guard_released = True
        try:
            startup_guard.close()
        finally:
            if startup_guard_atexit_registered:
                atexit.unregister(release_startup_guard)
                startup_guard_atexit_registered = False

    prepared_database: os.stat_result | None = None
    try:
        with ExitStack() as factory:
            guard = startup_guard if start_background else factory
            guard.enter_context(runtime_lifecycle_guard(config.PATHS))
            if recover_pending_restore(
                config.PATHS,
                lifecycle_lock_held=True,
            ):
                config.reload_after_restore()
                first_run.refresh_startup_state()
            path = database.resolve_db_path()
            needs_initialization = first_run.needs_initialization()
            fresh_install = needs_initialization and not os.path.lexists(path)
            if fresh_install:
                # 表单渲染只读配置，不能由普通 config.get 晋升未完成的恢复备份。
                with config._lock:
                    if config._cache is None:
                        _payload, values, _error = first_run._read_env_snapshot(config.PATHS)
                        config._cache = values
                # 首装表单只用进程内会话密钥；数据库、env 与签名密钥在提交时一起发布。
                secret_key = web_secret.configured_web_secret() or secrets.token_urlsafe(48)
                release_startup_guard()
            else:
                with config.runtime_config_read_guard():
                    established = _validate_runtime_storage(path, needs_initialization=needs_initialization)
                    production = config.get("APP_ENV", "development").strip().lower() == "production"
                    if production and config.web_credentials()[1] == "123456":
                        raise RuntimeError("生产模式禁止使用默认 Web 密码")
                    persist_secret = not web_secret.configured_web_secret()
                    if persist_secret:
                        # 旧安装发布新密钥前，先迁移库并建立持久化授权。
                        _initialize_runtime_storage(established=established)
                    secret_key = _secret_key()
                    if persist_secret:
                        config.set_and_save({"WEB_SECRET_KEY": secret_key})
                        prepared_database = path.stat()
                        logger.info("安装未配置 WEB_SECRET_KEY，已自动生成并持久化会话密钥")
    except BaseException:
        release_startup_guard()
        raise

    @asynccontextmanager
    async def installed_lifespan(_app: FastAPI):
        nonlocal prepared_database, startup_guard_writers_stopped
        _app.state.ready = False
        with ExitStack() as lifetime:
            lifetime.callback(release_startup_guard)
            lifetime.enter_context(runtime_lifecycle_guard(config.PATHS))
            # 旧版密钥引导完成的初始化只供当前启动使用；换库或重入要重新恢复。
            prepared, prepared_database = prepared_database, None
            needs_initialization = first_run.needs_initialization()
            with config.runtime_config_read_guard():
                path = database.resolve_db_path()
                established = _validate_runtime_storage(path, needs_initialization=needs_initialization)
                if prepared is None or not established or not os.path.samestat(path.stat(), prepared):
                    _initialize_runtime_storage(established=established)
            try:
                from app.modules.strm import parse_strm_sources

                configured_sources, source_error = parse_strm_sources(
                    config.get("GY_STRM_SOURCE_DIRS", ""),
                    require_nonempty=False,
                )
                if source_error:
                    logger.warning(
                        "STRM 来源快照恢复跳过：当前配置无效"
                    )
                else:
                    recovered_retirements = database.reconcile_configured_strm_sources(
                        configured_sources,
                        config.get("STRM_ROOT", "").strip(),
                    )
                    if recovered_retirements:
                        logger.warning(
                            "已恢复中断的 STRM 来源退役状态 count=%s",
                            len(recovered_retirements),
                        )
            except Exception as exc:
                # 恢复失败不能阻断服务启动；保留快照供下次重试，且不执行
                # 任何来源清理，避免把不确定状态转化为破坏性操作。
                logger.warning(
                    "STRM 来源快照恢复失败 type=%s", type(exc).__name__
                )
            from app.modules.recognition_knowledge import ensure_seed_knowledge

            ensure_seed_knowledge()
            logger.info("数据库已初始化")
            from app.modules.media_proxy import (
                get_media_proxy_manager,
                shutdown_signed_media_probe_runtime,
                start_signed_media_probe_runtime,
            )

            proxy_manager = get_media_proxy_manager()
            _app.state.media_proxy_manager = proxy_manager
            from app.indexers.runtime import bind_indexer_event_loop, indexer_result_available
            from app.repositories.media_subscriptions import bind_candidate_results

            indexer_event_loop = asyncio.get_running_loop()
            previous_exception_handler = indexer_event_loop.get_exception_handler()

            def _silence_proactor_connection_lost(
                loop: asyncio.AbstractEventLoop, context: dict
            ) -> None:
                exception = context.get("exception")
                if isinstance(exception, ConnectionResetError) or (
                    isinstance(exception, OSError)
                    and getattr(exception, "winerror", None) == 10054
                ):
                    return
                msg = str(context.get("message") or "")
                handle_str = str(context.get("handle") or "")
                if "_call_connection_lost" in handle_str or "_call_connection_lost" in msg:
                    if isinstance(exception, (ConnectionResetError, OSError)):
                        return
                if previous_exception_handler is not None:
                    previous_exception_handler(loop, context)
                else:
                    loop.default_exception_handler(context)

            indexer_bound = False
            exception_handler_installed = False
            try:
                indexer_event_loop.set_exception_handler(
                    _silence_proactor_connection_lost
                )
                exception_handler_installed = True
                bind_indexer_event_loop(indexer_event_loop)
                indexer_bound = True
                # 先撤下随旧进程失效的候选，再允许两级通知队列投递及新巡检发布。
                lifetime.enter_context(bind_candidate_results(indexer_result_available))
                # 后台媒体订阅线程可能立即使用全局 Indexer；必须先绑定其唯一
                # 异步运行循环，避免启动窗口内创建跨循环的 HTTP 客户端。
                if start_background:
                    startup_guard_writers_stopped = False
                    start_signed_media_probe_runtime()
                    start_background_services()
                    await proxy_manager.start()
                _app.state.ready = True
                yield
            finally:
                _app.state.ready = False
                shutdown_complete = startup_guard_writers_stopped
                # 先停止会调用 discovery/indexer 的后台生产者及工作线程，
                # 再释放其运行时，避免关机窗口内出现资源已关闭但巡检仍在访问。
                from app.indexers.runtime import begin_indexer_shutdown

                if indexer_bound:
                    begin_indexer_shutdown(indexer_event_loop)
                # bind 失败表示当前 lifespan 从未取得全局 Indexer 运行时所有权；
                # 此时不能在当前 loop 上关闭可能仍属于独立线程/另一应用的客户端。
                runtime_safe_to_close = indexer_bound
                if start_background and indexer_bound:
                    # 媒体订阅 worker 可能正等待提交到本生命周期循环的 Indexer
                    # 协程；若在主循环线程同步 join，会让双方互相等待直到停止超时。
                    try:
                        runtime_safe_to_close = await asyncio.to_thread(
                            stop_background_services
                        )
                        shutdown_complete = runtime_safe_to_close
                    except Exception as exc:
                        runtime_safe_to_close = False
                        shutdown_complete = False
                        logger.warning(
                            "停止后台服务失败，保留运行时直到进程退出 type=%s",
                            type(exc).__name__,
                        )

                from app.discovery.calendar.service import shutdown_calendar_service
                from app.discovery.search import shutdown_discovery_search_service
                from app.discovery.service import shutdown_discovery_service
                from app.indexers.runtime import (
                    shutdown_indexer_service,
                    unbind_indexer_event_loop,
                )
                from app.modules.directory_scrape import close_directory_scrape_service
                from app.modules.local_media_service import close_local_media_service
                from app.routes.discovery_image import close_poster_session

                try:
                    if runtime_safe_to_close:
                        for label, closer in (
                            ("free-calendar", shutdown_calendar_service),
                            ("discovery", shutdown_discovery_service),
                            ("discovery-search", shutdown_discovery_search_service),
                            ("directory-scrape", close_directory_scrape_service),
                            ("local-media", close_local_media_service),
                        ):
                            try:
                                closed = closer()
                            except Exception as exc:
                                shutdown_complete = False
                                logger.warning(
                                    "关闭 %s 运行时失败 type=%s",
                                    label,
                                    type(exc).__name__,
                                )
                            else:
                                if closed is False:
                                    shutdown_complete = False
                                    logger.warning(
                                        "关闭 %s 运行时尚未完成，已保留资源供后续重试",
                                        label,
                                    )
                        try:
                            await shutdown_indexer_service()
                        except Exception as exc:
                            shutdown_complete = False
                            logger.warning(
                                "关闭 indexer 运行时失败 type=%s",
                                type(exc).__name__,
                            )
                    elif indexer_bound:
                        logger.warning(
                            "媒体订阅检查尚未收敛，本次关机跳过 discovery/indexer runtime 销毁"
                        )
                    try:
                        close_poster_session()
                    except Exception as exc:
                        logger.warning(
                            "关闭探索海报连接池失败 type=%s", type(exc).__name__
                        )
                    proxy_runtime_stopped = False
                    if start_background and indexer_bound:
                        try:
                            await proxy_manager.stop()
                            proxy_runtime_stopped = True
                        except Exception as exc:
                            shutdown_complete = False
                            logger.warning(
                                "关闭媒体反代运行时失败 type=%s",
                                type(exc).__name__,
                            )
                    if start_background and indexer_bound and proxy_runtime_stopped:
                        try:
                            probe_runtime_stopped = await asyncio.to_thread(
                                shutdown_signed_media_probe_runtime,
                                5.0,
                            )
                            if not probe_runtime_stopped:
                                shutdown_complete = False
                                logger.warning(
                                    "媒体直链探测线程仍在收尾，已停止新任务准入"
                                )
                        except Exception as exc:
                            shutdown_complete = False
                            logger.warning(
                                "关闭媒体直链探测线程池失败 type=%s",
                                type(exc).__name__,
                            )
                finally:
                    if runtime_safe_to_close and indexer_bound:
                        unbind_indexer_event_loop(indexer_event_loop)
                    elif indexer_bound:
                        logger.warning(
                            "索引器运行时保持关闭门控，等待进程退出，避免存活 worker 跨事件循环复用客户端"
                        )
                    if (
                        exception_handler_installed
                        and indexer_event_loop.get_exception_handler()
                        is _silence_proactor_connection_lost
                    ):
                        indexer_event_loop.set_exception_handler(
                            previous_exception_handler
                        )
                    startup_guard_writers_stopped = shutdown_complete

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        from app.modules.subscription_calendar import SubscriptionCalendar

        # 正常启动和网页初装完成共享同一个服务生命周期，不启动第二套Web服务器。
        async with AsyncExitStack() as lifetime:
            lifetime.enter_context(runtime_lifecycle_guard(config.PATHS))
            _app.state.gcid_exports = GCIDExports()
            _app.state.subscription_calendar = SubscriptionCalendar()
            activation_lock = asyncio.Lock()

            async def activate_runtime():
                nonlocal startup_guard_released, startup_guard_atexit_registered
                async with activation_lock:
                    if _app.state.ready:
                        return
                    if not startup_guard_writers_stopped:
                        raise RuntimeError("上次运行时尚未停止，请重启服务")
                    if start_background and startup_guard_released:
                        # 首装激活后与已有安装持有相同的进程租约；写入者未停完不能释放给恢复操作。
                        with startup_guard_state_lock:
                            startup_guard.enter_context(runtime_lifecycle_guard(config.PATHS))
                            startup_guard_released = False
                            atexit.register(release_startup_guard)
                            startup_guard_atexit_registered = True
                    await lifetime.enter_async_context(installed_lifespan(_app))

            _app.state.activate_runtime = activate_runtime
            try:
                if not fresh_install or not first_run.needs_initialization():
                    await activate_runtime()
                yield
            finally:
                await asyncio.to_thread(_app.state.subscription_calendar.close)
                _app.state.gcid_exports.close()
                _app.state.activate_runtime = None

    try:
        app = FastAPI(title="MediaFlux", docs_url=None, redoc_url=None, lifespan=lifespan)
        app.state.background_services_enabled = start_background
        app.state.ready = False
        app.state.setup_secret_key = secret_key if fresh_install else None
        app.state.release_startup_lifecycle_guard = release_startup_guard
        app.add_middleware(AgentBodyLimitMiddleware)
        app.add_middleware(SecurityMiddleware)
        app.add_middleware(
            SessionMiddleware,
            secret_key=secret_key,
            session_cookie="session",
            max_age=config.get_int("SESSION_LIFETIME_MINUTES", 720) * 60,
            same_site="lax",
            https_only=config.get_bool("SESSION_COOKIE_SECURE", False),
        )
        static_files = CachedStaticFiles(directory=str(APP_DIR / "static"))
        app.mount("/static", StaticTextGZipMiddleware(static_files), name="static")

        from app.routes.agent_api import router as agent_api_router
        from app.routes.api import router as api_router
        from app.routes.auth import router as auth_router
        from app.routes.discovery_api import router as discovery_api_router
        from app.routes.discovery_image import router as discovery_image_router
        from app.routes.downloads_api import router as download_router
        from app.routes.guangya_api import router as gy_router
        from app.routes.guangya_scrape_api import router as guangya_scrape_router
        from app.routes.indexers_api import router as indexers_api_router
        from app.routes.jellyfin_api import router as jellyfin_api_router
        from app.routes.local_media_api import router as local_media_api_router
        from app.routes.logs_api import router as logs_router
        from app.routes.media_image import router as media_image_router
        from app.routes.media_libraries_api import router as media_libraries_api_router
        from app.routes.media_proxy_api import router as media_proxy_api_router
        from app.routes.offline_api import router as offline_router
        from app.routes.pages import router as pages_router
        from app.routes.proxy import router as proxy_router
        from app.routes.recognition_knowledge_api import (
            router as recognition_knowledge_api_router,
        )
        from app.routes.rss_api import router as rss_router
        from app.routes.share_api import router as share_router
        from app.routes.strm_api import router as strm_router
        from app.routes.subscriptions_api import router as subscriptions_router
        from app.routes.tools_api import router as tools_router

        for router in (
            auth_router, pages_router, api_router, proxy_router, gy_router,
            guangya_scrape_router,
            rss_router, subscriptions_router, strm_router, download_router,
            tools_router, logs_router, offline_router, share_router,
            media_image_router, media_proxy_api_router,
            discovery_api_router, discovery_image_router, indexers_api_router,
            local_media_api_router, media_libraries_api_router, jellyfin_api_router, agent_api_router,
            recognition_knowledge_api_router,
        ):
            app.include_router(router)

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon():
            return FileResponse(APP_DIR / "static" / "favicon.svg", media_type="image/svg+xml")

        @app.get("/healthz", name="healthz")
        async def healthz():
            return {"status": "ok"}

        @app.get("/readyz", name="readyz")
        async def readyz(request: Request):
            from urllib.parse import urlsplit

            from app.version import BuildInfo

            ready = bool(getattr(request.app.state, "ready", False))
            payload = {
                "service": "MediaFlux",
                "status": "ready" if ready else "starting",
                "version": BuildInfo.current().version,
            }
            response = JSONResponse(payload, status_code=200 if ready else 503)
            response.headers["Cache-Control"] = "no-store"
            origin = (request.headers.get("origin") or "").strip()
            if origin:
                parsed = urlsplit(origin)
                if (
                    parsed.scheme in {"http", "https"}
                    and parsed.hostname
                    and parsed.hostname == request.url.hostname
                    and parsed.username is None
                    and parsed.password is None
                    and parsed.path in {"", "/"}
                    and not parsed.query
                    and not parsed.fragment
                ):
                    response.headers["Access-Control-Allow-Origin"] = origin
                    response.headers["Vary"] = "Origin"
            return response

        @app.exception_handler(HTTPException)
        async def handle_http_error(request: Request, exc: HTTPException):
            if request.url.path.startswith("/api/"):
                return JSONResponse({"error": exc.detail or "request failed"}, status_code=exc.status_code)
            return PlainTextResponse(exc.detail, status_code=exc.status_code)

        @app.exception_handler(Exception)
        async def handle_unexpected_error(request: Request, exc: Exception):
            # ServerErrorMiddleware 在调用此 handler 后仍会重新抛出异常，Uvicorn 会
            # 记录一份完整 traceback。应用侧只保留请求摘要，避免同一堆栈打印两遍。
            logger.error(
                "未处理请求异常 method=%s path=%s type=%s",
                request.method,
                request.url.path,
                type(exc).__name__,
            )
            if request.url.path.startswith("/api/"):
                return JSONResponse({"error": "internal server error"}, status_code=500)
            return PlainTextResponse("Internal Server Error", status_code=500)

    except BaseException:
        release_startup_guard()
        raise
    if not startup_guard_released:
        # 仅在应用完整构造成功后注册进程退出兜底；正常 lifespan/启动器
        # 释放时会同步注销，避免重复应用工厂积累 closure。
        atexit.register(release_startup_guard)
        startup_guard_atexit_registered = True

    return app


def run(*, host: str | None = None, port: int | None = None) -> None:
    serve_on(first_run.resolve_bind_host(host), config.flask_port() if port is None else port)


def serve_on(effective_host: str, effective_port: int) -> None:
    """在已确定的监听地址运行唯一 ASGI 服务，并释放启动预留。"""
    logger.info(f"MediaFlux FastAPI 启动于 {effective_host}:{effective_port}")
    try:
        uvicorn.run(
            app,
            host=effective_host,
            port=effective_port,
            workers=1,
            reload=False,
            log_level="info",
            log_config=None,
            access_log=False,
        )
    finally:
        release = getattr(app.state, 'release_startup_lifecycle_guard', None)
        if release is not None:
            release()


app = create_app(start_background=True)
