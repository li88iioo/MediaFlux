from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.indexers import runtime


class FakeRegistry:
    def ids(self):
        return ("nyaa", "mikan", "btbtla", "aipan", "dygang", "ys5266", "tpb", "sukebei")

    def enabled_ids(self):
        return ("nyaa",)


class IndexerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def _initialize_lifespan_fixture(self):
        from contextlib import ExitStack

        from tests.support import initialized_web_runtime

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(initialized_web_runtime())
        # A first import also constructs main.app. It owns a startup guard even
        # though these tests only enter the separately-created app's lifespan.
        import sys
        if "app.main" not in sys.modules:
            import app.main as main

            def cleanup_import():
                import app
                try:
                    main.app.state.release_startup_lifecycle_guard()
                finally:
                    sys.modules.pop("app.main", None)
                    app.__dict__.pop("main", None)
            stack.callback(cleanup_import)

    def tearDown(self):
        runtime.unbind_indexer_event_loop()
        runtime._service = None

    def test_agent_readiness_uses_sites_when_page_search_is_hidden(self):
        from tests.test_agent_indexer_actions import FakeIndexerService

        with patch.dict(os.environ, {"INDEXER_SEARCH_ENABLED": "0"}), patch.object(
            runtime, "get_indexer_service", return_value=FakeIndexerService(),
        ):
            result = runtime.source_readiness(scope="agent")
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["indexer_enabled"])
        self.assertEqual(result["counts"]["searchable"], 1)

    def test_build_service_adds_sukebei_only_once_when_enabled(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_ENABLED_SITES":
                return "nyaa"
            return default

        def get_bool(key, default=False):
            if key == "INDEXER_SUKEBEI_ENABLED":
                return True
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch(
            "app.indexers.runtime.config.get_bool", side_effect=get_bool,
        ), patch(
            "app.indexers.runtime.build_default_registry", return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(service.enabled_site_ids, frozenset({"nyaa", "sukebei"}))

    def test_explicit_sukebei_authorization_survives_manual_site_normalization(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_ENABLED_SITES":
                return "btbtla"
            if key == "INDEXER_SITE_CONFIG_VERSION":
                return ""
            return default

        def get_bool(key, default=False):
            if key == "INDEXER_SUKEBEI_ENABLED":
                return True
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch("app.indexers.runtime.config.get_bool", side_effect=get_bool), patch(
            "app.indexers.runtime.build_default_registry", return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(
            service.enabled_site_ids,
            frozenset({"btbtla", "sukebei"}),
        )

    def test_build_service_passes_configured_user_agent_to_registry(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_USER_AGENT":
                return "MediaFlux/Test"
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch(
            "app.indexers.runtime.config.get_bool",
            side_effect=lambda _key, default: default,
        ), patch(
            "app.indexers.runtime.build_default_registry",
            return_value=registry,
        ) as build:
            service = runtime.build_indexer_service()

        build.assert_called_once_with(
            user_agent="MediaFlux/Test",
            nyaa_endpoint_timeout_seconds=4.0,
            mikan_endpoint_timeout_seconds=10,
            btbtla_min_interval_seconds=5,
            btbtla_page_size=40,
            btbtla_cache_ttl_seconds=120,
        )
        self.assertIs(service.registry, registry)

    def test_build_service_uses_full_configured_site_budget_for_mikan(self):
        for configured, expected in ((1, 2), (17, 17), (100, 60)):
            with self.subTest(configured=configured), patch(
                "app.indexers.runtime.config.get", side_effect=lambda _key, default="": default,
            ), patch(
                "app.indexers.runtime.config.get_int",
                side_effect=lambda key, default: configured if key == "INDEXER_SITE_TIMEOUT_SECONDS" else default,
            ), patch(
                "app.indexers.runtime.config.get_bool", side_effect=lambda _key, default: default,
            ), patch(
                "app.indexers.runtime.build_default_registry", return_value=FakeRegistry(),
            ) as build:
                service = runtime.build_indexer_service()

                self.assertEqual(build.call_args.kwargs["mikan_endpoint_timeout_seconds"], expected)
                self.assertEqual(service.site_timeout_seconds, expected)

    def test_default_registry_passes_mikan_budget_without_changing_http_safety(self):
        from app.indexers.providers.mikan import MikanAdapter
        from app.indexers.registry import build_default_registry

        clients = {site_id: object() for site_id in (*FakeRegistry().ids(), "kpkuang") if site_id != "mikan"}
        http = object()
        with patch("app.indexers.registry.FixedHostHttpClient", return_value=http) as build_http:
            registry = build_default_registry(http_clients=clients, mikan_endpoint_timeout_seconds=17)

        build_http.assert_called_once_with(
            allowed_hosts={"mikanani.me", "mikanime.tv"},
            user_agent="MediaFlux/1.0",
            timeout_seconds=17,
            pin_resolved_address=True,
            max_response_bytes=8 * 1024 * 1024,
        )
        adapter = registry.get("mikan")
        self.assertIsInstance(adapter, MikanAdapter)
        self.assertIs(adapter.http, http)
        self.assertEqual(adapter.endpoint_timeout_seconds, 17)
        self.assertEqual(adapter.search_timeout_overhead_seconds(), 17)

    def test_build_service_enables_env_example_default_sites(self):
        registry = FakeRegistry()

        with patch("app.indexers.runtime.config.get", side_effect=lambda _key, default="": default), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch(
            "app.indexers.runtime.config.get_bool",
            return_value=False,
        ), patch(
            "app.indexers.runtime.build_default_registry",
            return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(
            service.enabled_site_ids,
            frozenset({"nyaa", "mikan", "btbtla", "tpb"}),
        )

    def test_unversioned_combined_selection_does_not_expand_btbtla(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_ENABLED_SITES":
                return "nyaa,btbtla,tpb"
            if key == "INDEXER_SITE_CONFIG_VERSION":
                return ""
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch("app.indexers.runtime.config.get_bool", return_value=False), patch(
            "app.indexers.runtime.build_default_registry", return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(
            service.enabled_site_ids,
            frozenset({"nyaa", "btbtla", "tpb"}),
        )

    def test_persisted_agent_only_ids_never_enter_manual_enabled_set(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_ENABLED_SITES":
                return "nyaa,btbtla,ys5266"
            if key == "INDEXER_SITE_CONFIG_VERSION":
                return "2"
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch("app.indexers.runtime.config.get_bool", return_value=False), patch(
            "app.indexers.runtime.build_default_registry", return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(service.enabled_site_ids, frozenset({"nyaa", "btbtla"}))

    def test_default_registry_registers_each_former_combined_source_independently(self):
        from types import SimpleNamespace

        from app.indexers.registry import build_default_registry

        clients = {site_id: object() for site_id in FakeRegistry().ids()}
        clients["kpkuang"] = object()
        btbtla_adapter = SimpleNamespace(site_id="btbtla", default_enabled=True)
        with patch(
            "app.indexers.registry.BTBtlaAdapter", return_value=btbtla_adapter
        ) as build_btbtla:
            registry = build_default_registry(
                http_clients=clients,
                btbtla_page_size=37,
                btbtla_cache_ttl_seconds=73,
            )

        self.assertEqual(
            registry.ids(),
            ("nyaa", "sukebei", "mikan", "btbtla", "aipan", "dygang", "ys5266", "kpkuang", "tpb"),
        )
        self.assertEqual(build_btbtla.call_args.kwargs["page_size"], 37)
        self.assertEqual(build_btbtla.call_args.kwargs["cache_ttl_seconds"], 73)
        for site_id in ("aipan", "dygang", "ys5266"):
            self.assertEqual(registry.get(site_id).site_id, site_id)

    def test_build_service_ignores_retired_site_in_persisted_selection(self):
        registry = FakeRegistry()

        def get_value(key, default=""):
            if key == "INDEXER_ENABLED_SITES":
                return "nyaa,animetosho"
            return default

        with patch("app.indexers.runtime.config.get", side_effect=get_value), patch(
            "app.indexers.runtime.config.get_int",
            side_effect=lambda _key, default: default,
        ), patch(
            "app.indexers.runtime.config.get_bool",
            return_value=False,
        ), patch(
            "app.indexers.runtime.build_default_registry",
            return_value=registry,
        ):
            service = runtime.build_indexer_service()

        self.assertEqual(service.enabled_site_ids, frozenset({"nyaa"}))

    def test_old_onelou_only_selection_does_not_enable_other_providers(self):
        with patch("app.indexers.runtime.config.get", side_effect=lambda key, default="": "1lou" if key == "INDEXER_ENABLED_SITES" else default), patch(
            "app.indexers.runtime.config.get_int", side_effect=lambda key, default: default,
        ), patch("app.indexers.runtime.config.get_bool", return_value=False), patch(
            "app.indexers.runtime.build_default_registry", return_value=FakeRegistry(),
        ):
            service = runtime.build_indexer_service()
        self.assertEqual(service.enabled_site_ids, frozenset())

    async def test_sync_bridge_without_binding_reuses_and_closes_standalone_loop(self):
        observed: list[asyncio.AbstractEventLoop] = []
        closed_on: list[asyncio.AbstractEventLoop] = []

        async def capture_loop():
            observed.append(asyncio.get_running_loop())
            return "ok"

        first = await asyncio.to_thread(
            runtime.run_indexer_awaitable_sync, capture_loop(), timeout_seconds=1.0,
        )
        second = await asyncio.to_thread(
            runtime.run_indexer_awaitable_sync, capture_loop(), timeout_seconds=1.0,
        )
        service = Mock()

        async def close():
            closed_on.append(asyncio.get_running_loop())

        service.aclose = close
        runtime._service = service
        stopped = await asyncio.to_thread(runtime._stop_standalone_runtime, 1.0)

        self.assertEqual((first, second), ("ok", "ok"))
        self.assertEqual(len(observed), 2)
        self.assertIs(observed[0], observed[1])
        self.assertEqual(closed_on, [observed[0]])
        self.assertTrue(stopped)
        self.assertIsNone(runtime._runtime_loop)

    def test_standalone_process_exit_closes_browser_session_before_executor(self):
        script = """
import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from app.clients.http import BrowserImpersonatingHttpClient
from app.indexers import runtime

marker = Path(sys.argv[1])
client = BrowserImpersonatingHttpClient(allowed_hosts={"example.com"})
client._session = SimpleNamespace(close=lambda: marker.write_text("closed"))
runtime._service = SimpleNamespace(aclose=client.aclose)
runtime.run_indexer_awaitable_sync(asyncio.to_thread(lambda: None), timeout_seconds=2)
if sys.argv[2] == "explicit":
    runtime.unbind_indexer_event_loop()
"""
        with tempfile.TemporaryDirectory() as temporary:
            for mode in ("exit", "explicit"):
                with self.subTest(mode=mode):
                    marker = Path(temporary) / mode
                    result = subprocess.run(
                        [sys.executable, "-c", script, str(marker), mode],
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(marker.exists(), result.stdout + result.stderr)
                    self.assertEqual(marker.read_text(), "closed")
                    self.assertNotIn("RuntimeError", result.stderr)

    async def test_standalone_shutdown_failure_keeps_runtime_handles_for_retry(self):
        async def capture_loop():
            return asyncio.get_running_loop()

        owner_loop = await asyncio.to_thread(
            runtime.run_indexer_awaitable_sync,
            capture_loop(),
            timeout_seconds=1.0,
        )
        thread = runtime._standalone_thread
        service = Mock()
        service.aclose = AsyncMock(
            side_effect=[RuntimeError("close failed once"), None]
        )
        runtime._service = service

        first = await asyncio.to_thread(runtime._stop_standalone_runtime, 0.2)
        self.assertFalse(first)
        self.assertIs(runtime._runtime_loop, owner_loop)
        self.assertIs(runtime._standalone_loop, owner_loop)
        self.assertIs(runtime._standalone_thread, thread)
        self.assertTrue(runtime._runtime_stopping)
        assert thread is not None
        self.assertTrue(thread.is_alive())

        second = await asyncio.to_thread(runtime._stop_standalone_runtime, 1.0)
        self.assertTrue(second)
        self.assertEqual(service.aclose.await_count, 2)
        self.assertIsNone(runtime._runtime_loop)
        self.assertIsNone(runtime._standalone_loop)
        self.assertIsNone(runtime._standalone_thread)
        self.assertFalse(runtime._runtime_stopping)

    async def test_async_bridge_without_binding_uses_standalone_loop(self):
        caller_loop = asyncio.get_running_loop()

        async def capture_loop():
            return asyncio.get_running_loop()

        observed = await runtime.run_indexer_awaitable(
            capture_loop(), timeout_seconds=1.0,
        )

        self.assertIsNot(observed, caller_loop)
        self.assertIs(observed, runtime._standalone_loop)
        self.assertTrue(await asyncio.to_thread(runtime._stop_standalone_runtime, 1.0))

    async def test_sync_bridge_runs_on_bound_lifespan_loop(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        observed: list[asyncio.AbstractEventLoop] = []

        async def capture_loop():
            observed.append(asyncio.get_running_loop())
            return "ok"

        result = await asyncio.to_thread(
            runtime.run_indexer_awaitable_sync,
            capture_loop(),
            timeout_seconds=1.0,
        )

        self.assertEqual(result, "ok")
        self.assertEqual(observed, [owner_loop])

    async def test_cancelled_sdk_search_does_not_start_provider(self):
        from app import sdk
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from app.indexers.service import IndexerService
        from tests.test_indexer_service import FakeAdapter

        runtime.bind_indexer_event_loop(asyncio.get_running_loop())
        adapter = FakeAdapter("nyaa")
        service = IndexerService(registry=IndexerRegistry({"nyaa": adapter}), result_store=IndexerResultStore())
        try:
            with patch.object(runtime, "get_indexer_service", return_value=service), sdk.call_owner(
                "reader", cancelled=lambda: True,
            ):
                with self.assertRaises(InterruptedError):
                    await asyncio.to_thread(sdk.resources.search, "Demo", sites=["nyaa"])
            self.assertEqual(adapter.calls, 0)
        finally:
            await service.aclose()

    async def test_sync_bridge_keeps_completion_that_races_poll_timeout(self):
        from concurrent.futures import Future

        class CompletingFuture(Future):
            def result(self, timeout=None):
                if not self.done():
                    # 模拟一次等待已超时、但检查done前服务刚完成的窗口。
                    self.set_result("ready")
                    raise TimeoutError()
                return super().result(timeout)

        async def read():
            return "ready"

        runtime.bind_indexer_event_loop(asyncio.get_running_loop())
        pending = read()
        try:
            with patch.object(runtime, "_submit_to_runtime_loop", return_value=CompletingFuture()):
                result = await asyncio.to_thread(runtime.run_indexer_awaitable_sync, pending,
                                                 cancelled=lambda: False)
            self.assertEqual(result, "ready")
        finally:
            pending.close()

    async def test_sync_bridge_keeps_completion_that_races_cancellation_check(self):
        from concurrent.futures import Future

        future = Future[str]()
        checks = 0

        def cancelled():
            nonlocal checks
            checks += 1
            if checks == 1:
                return False  # Entry check before submitting the operation.
            future.set_result("ready")
            return True

        async def read():
            return "ready"

        runtime.bind_indexer_event_loop(asyncio.get_running_loop())
        pending = read()
        try:
            with patch.object(runtime, "_submit_to_runtime_loop", return_value=future):
                result = await asyncio.to_thread(runtime.run_indexer_awaitable_sync, pending,
                                                 cancelled=cancelled)
            self.assertEqual(result, "ready")
        finally:
            pending.close()

    async def test_sdk_search_cancellation_preserves_other_waiter_and_allows_retry(self):
        from app import sdk
        from app.indexers.models import IndexerMediaSearchRequest
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from app.indexers.service import IndexerService
        from tests.test_indexer_service import FakeAdapter

        runtime.bind_indexer_event_loop(asyncio.get_running_loop())
        for shared in (False, True):
            with self.subTest(shared=shared):
                entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
                stop = threading.Event()

                class GatedAdapter(FakeAdapter):
                    async def search(self, request):
                        entered.set()
                        try:
                            await release.wait()
                            return await super().search(request)
                        finally:
                            finished.set()

                adapter = GatedAdapter("nyaa")
                service = IndexerService(registry=IndexerRegistry({"nyaa": adapter}),
                                         result_store=IndexerResultStore(),
                                         site_timeout_seconds=3, total_timeout_seconds=4)
                workers: list[asyncio.Task[object]] = []
                other = None
                try:
                    with patch.object(runtime, "get_indexer_service", return_value=service):
                        with sdk.call_owner("reader", cancelled=stop.is_set):
                            worker = asyncio.create_task(asyncio.to_thread(sdk.resources.search, "Demo", sites=["nyaa"]))
                        workers.append(worker)
                        await asyncio.wait_for(entered.wait(), 1)
                        if shared:
                            other = asyncio.create_task(service.search_media(
                                IndexerMediaSearchRequest.create(title="Demo"), ["nyaa"], scope="agent"))
                            workers.append(other)
                            # 等第二个真实等待者接入后再取消第一个，避免调度竞态。
                            async with asyncio.timeout(1):
                                while sum(service._search_waiters.values()) < 2:
                                    await asyncio.sleep(0)
                        stop.set()
                        done, _ = await asyncio.wait([worker], timeout=0.5)
                        self.assertIn(worker, done, "取消后同步SDK仍被慢站点阻塞")
                        with self.assertRaises(InterruptedError):
                            worker.result()
                        if shared:
                            self.assertFalse(finished.is_set(), "取消一个等待者不能终止其他请求共享的搜索")
                        else:
                            await asyncio.wait_for(finished.wait(), 1)
                        release.set()
                        if other is not None:
                            self.assertEqual((await other).sites_succeeded, ("nyaa",))
                        result = await asyncio.to_thread(sdk.resources.search, "Demo", sites=["nyaa"])
                        self.assertEqual(result["sites_succeeded"], ["nyaa"])
                        self.assertTrue(result["complete"])
                finally:
                    release.set()
                    await asyncio.gather(*workers, return_exceptions=True)
                    await service.aclose()

    async def test_sync_bridge_closes_service_on_same_bound_loop(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        closed_on: list[asyncio.AbstractEventLoop] = []
        service = Mock()

        async def close():
            closed_on.append(asyncio.get_running_loop())

        service.aclose = close
        runtime._service = service

        await asyncio.to_thread(
            runtime.run_indexer_awaitable_sync,
            runtime.shutdown_indexer_service(),
            timeout_seconds=1.0,
        )

        self.assertEqual(closed_on, [owner_loop])
        self.assertIsNone(runtime._service)

    async def test_async_bridge_from_worker_loop_runs_on_bound_lifespan_loop(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        observed: list[asyncio.AbstractEventLoop] = []

        async def capture_loop():
            observed.append(asyncio.get_running_loop())
            return "ok"

        def run_from_worker_loop():
            return asyncio.run(
                runtime.run_indexer_awaitable(
                    capture_loop(), timeout_seconds=1.0
                )
            )

        result = await asyncio.to_thread(run_from_worker_loop)

        self.assertEqual(result, "ok")
        self.assertEqual(observed, [owner_loop])

    async def test_async_bridge_accepts_generic_awaitable_on_bound_loop(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        observed: list[asyncio.AbstractEventLoop] = []

        class GenericAwaitable:
            def __await__(self):
                async def capture():
                    observed.append(asyncio.get_running_loop())
                    return "ok"

                return capture().__await__()

        def run_from_worker_loop():
            return asyncio.run(runtime.run_indexer_awaitable(GenericAwaitable()))

        result = await asyncio.to_thread(run_from_worker_loop)

        self.assertEqual(result, "ok")
        self.assertEqual(observed, [owner_loop])

    async def test_shutdown_gate_cancels_pending_bridge_and_rejects_new_work(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        entered = asyncio.Event()
        release = asyncio.Event()
        worker_result: list[BaseException] = []

        async def gated_call():
            entered.set()
            await release.wait()

        def worker_target():
            try:
                asyncio.run(runtime.run_indexer_awaitable(gated_call()))
            except BaseException as exc:
                worker_result.append(exc)

        worker = threading.Thread(target=worker_target, daemon=True)
        worker.start()
        await asyncio.wait_for(entered.wait(), timeout=1.0)

        self.assertEqual(runtime.begin_indexer_shutdown(owner_loop), 1)
        await asyncio.to_thread(worker.join, 1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(worker_result)

        async def rejected_call():
            return "unexpected"

        with self.assertRaisesRegex(RuntimeError, "正在关闭"):
            await runtime.run_indexer_awaitable(rejected_call())

    async def test_shutdown_wait_offloaded_from_owner_loop_allows_worker_bridge_to_finish(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)
        entered = asyncio.Event()
        release = asyncio.Event()
        worker_done = threading.Event()
        stop_called_on: list[int] = []

        async def gated_call():
            entered.set()
            await release.wait()
            return "ok"

        def worker_target():
            try:
                asyncio.run(runtime.run_indexer_awaitable(gated_call()))
            finally:
                worker_done.set()

        worker = threading.Thread(target=worker_target, daemon=True)
        worker.start()
        await asyncio.wait_for(entered.wait(), timeout=1.0)

        def wait_for_worker():
            stop_called_on.append(threading.get_ident())
            worker.join(timeout=1.0)
            return not worker.is_alive()

        async def release_soon():
            await asyncio.sleep(0.02)
            release.set()

        release_task = asyncio.create_task(release_soon())
        started = time.monotonic()
        stopped = await asyncio.to_thread(wait_for_worker)
        elapsed = time.monotonic() - started
        await release_task

        self.assertTrue(stopped)
        self.assertTrue(worker_done.is_set())
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(stop_called_on), 1)
        self.assertNotEqual(stop_called_on[0], threading.get_ident())

    async def test_async_bridge_on_owner_loop_awaits_directly(self):
        owner_loop = asyncio.get_running_loop()
        runtime.bind_indexer_event_loop(owner_loop)

        async def capture_loop():
            return asyncio.get_running_loop()

        observed = await runtime.run_indexer_awaitable(capture_loop())

        self.assertIs(observed, owner_loop)

    async def test_lifespan_restores_exception_handler_when_indexer_bind_fails(self):
        self._initialize_lifespan_fixture()
        from app.main import create_app

        owner_loop = asyncio.get_running_loop()
        previous = owner_loop.get_exception_handler()
        delegated: list[dict] = []

        def original_handler(_loop, context):
            delegated.append(context)

        def bind_with_failure(loop):
            handler = loop.get_exception_handler()
            assert (handler) is not None
            handler(loop, {"message": "unsilenced runtime failure"})
            raise RuntimeError("bind failed")

        owner_loop.set_exception_handler(original_handler)
        proxy = Mock()
        proxy.start = AsyncMock()
        proxy.stop = AsyncMock()
        try:
            with patch(
                "app.main.database.init_db"
            ), patch(
                "app.modules.recognition_knowledge.ensure_seed_knowledge"
            ), patch(
                "app.modules.media_proxy.get_media_proxy_manager", return_value=proxy
            ), patch(
                "app.indexers.runtime.bind_indexer_event_loop",
                side_effect=bind_with_failure,
            ) as bind, patch(
                "app.indexers.runtime.begin_indexer_shutdown"
            ) as begin, patch(
                "app.indexers.runtime.unbind_indexer_event_loop"
            ) as unbind, patch(
                "app.discovery.service.shutdown_discovery_service"
            ) as shutdown_discovery, patch(
                "app.discovery.search.shutdown_discovery_search_service"
            ) as shutdown_search, patch(
                "app.modules.directory_scrape.close_directory_scrape_service"
            ) as close_directory_scrape, patch(
                "app.modules.local_media_service.close_local_media_service"
            ) as close_local_media, patch(
                "app.routes.discovery_image.close_poster_session"
            ) as close_poster, patch(
                "app.indexers.runtime.shutdown_indexer_service", new=AsyncMock()
            ) as shutdown_indexer:
                app = create_app(start_background=False)
                with self.assertRaisesRegex(RuntimeError, "bind failed"):
                    async with app.router.lifespan_context(app):
                        self.fail("lifespan must not start after bind failure")

            bind.assert_called_once_with(owner_loop)
            begin.assert_not_called()
            unbind.assert_not_called()
            shutdown_discovery.assert_not_called()
            shutdown_search.assert_not_called()
            close_directory_scrape.assert_not_called()
            close_local_media.assert_not_called()
            close_poster.assert_called_once_with()
            shutdown_indexer.assert_not_awaited()
            self.assertEqual(delegated, [{"message": "unsilenced runtime failure"}])
            self.assertIs(owner_loop.get_exception_handler(), original_handler)
        finally:
            owner_loop.set_exception_handler(previous)

    async def test_application_lifespan_offloads_background_shutdown(self):
        self._initialize_lifespan_fixture()
        from app.main import create_app

        owner_loop = asyncio.get_running_loop()
        owner_thread = threading.get_ident()
        stop_threads: list[int] = []
        owner_progress = asyncio.Event()
        proxy = Mock()
        proxy.start = AsyncMock()
        proxy.stop = AsyncMock()

        async def mark_owner_progress():
            owner_progress.set()

        def stop_background():
            stop_threads.append(threading.get_ident())
            future = asyncio.run_coroutine_threadsafe(mark_owner_progress(), owner_loop)
            future.result(timeout=1.0)
            return True

        with patch.object(owner_loop, "slow_callback_duration", 2.0), patch(
            "app.main.database.init_db"
        ), patch(
            "app.modules.recognition_knowledge.ensure_seed_knowledge"
        ), patch(
            "app.modules.media_proxy.get_media_proxy_manager", return_value=proxy
        ), patch(
            "app.modules.media_proxy.start_signed_media_probe_runtime"
        ) as start_probe_runtime, patch(
            "app.modules.media_proxy.shutdown_signed_media_probe_runtime",
            return_value=True,
        ) as stop_probe_runtime, patch(
            "app.indexers.runtime.bind_indexer_event_loop"
        ), patch(
            "app.indexers.runtime.unbind_indexer_event_loop"
        ), patch(
            "app.main.start_background_services"
        ), patch(
            "app.main.stop_background_services", side_effect=stop_background
        ), patch(
            "app.discovery.service.shutdown_discovery_service"
        ), patch(
            "app.discovery.search.shutdown_discovery_search_service"
        ), patch(
            "app.modules.directory_scrape.close_directory_scrape_service"
        ) as close_directory_scrape, patch(
            "app.indexers.runtime.shutdown_indexer_service", new=AsyncMock()
        ):
            app = create_app(start_background=True)
            async with app.router.lifespan_context(app):
                self.assertTrue(app.state.ready)

        self.assertTrue(owner_progress.is_set())
        self.assertEqual(len(stop_threads), 1)
        self.assertNotEqual(stop_threads[0], owner_thread)
        proxy.start.assert_awaited_once_with()
        proxy.stop.assert_awaited_once_with()
        close_directory_scrape.assert_called_once_with()
        start_probe_runtime.assert_called_once_with()
        stop_probe_runtime.assert_called_once_with(5.0)

    async def test_application_lifespan_keeps_shutdown_gate_when_workers_do_not_stop(self):
        self._initialize_lifespan_fixture()
        from app.main import create_app

        proxy = Mock()
        proxy.start = AsyncMock()
        proxy.stop = AsyncMock()
        begin = Mock()
        unbind = Mock()
        shutdown = AsyncMock()

        with patch(
            "app.main.database.init_db"
        ), patch(
            "app.modules.recognition_knowledge.ensure_seed_knowledge"
        ), patch(
            "app.modules.media_proxy.get_media_proxy_manager", return_value=proxy
        ), patch(
            "app.indexers.runtime.bind_indexer_event_loop"
        ), patch(
            "app.indexers.runtime.begin_indexer_shutdown", begin
        ), patch(
            "app.indexers.runtime.unbind_indexer_event_loop", unbind
        ), patch(
            "app.main.start_background_services"
        ), patch(
            "app.main.stop_background_services", return_value=False
        ), patch(
            "app.discovery.service.shutdown_discovery_service"
        ) as shutdown_discovery, patch(
            "app.discovery.search.shutdown_discovery_search_service"
        ) as shutdown_search, patch(
            "app.modules.directory_scrape.close_directory_scrape_service"
        ) as close_directory_scrape, patch(
            "app.indexers.runtime.shutdown_indexer_service", new=shutdown
        ):
            app = create_app(start_background=True)
            async with app.router.lifespan_context(app):
                self.assertTrue(app.state.ready)

        begin.assert_called_once()
        unbind.assert_not_called()
        shutdown.assert_not_awaited()
        shutdown_discovery.assert_not_called()
        shutdown_search.assert_not_called()
        close_directory_scrape.assert_not_called()
        proxy.stop.assert_awaited_once_with()


    async def test_shutdown_failure_keeps_service_handle_for_retry(self):
        service = Mock()
        service.aclose = AsyncMock(
            side_effect=[RuntimeError("registry still in use"), None]
        )
        runtime._service = service

        with self.assertRaisesRegex(RuntimeError, "registry still in use"):
            await runtime.shutdown_indexer_service()

        self.assertIs(runtime._service, service)
        await runtime.shutdown_indexer_service()
        self.assertIsNone(runtime._service)
        self.assertEqual(service.aclose.await_count, 2)


    async def test_shutdown_uses_service_lifecycle_hook(self):
        service = Mock()
        service.aclose = AsyncMock()
        service.registry = Mock()
        service.registry.aclose = AsyncMock()
        runtime._service = service

        await runtime.shutdown_indexer_service()

        service.aclose.assert_awaited_once_with()
        service.registry.aclose.assert_not_awaited()
        self.assertIsNone(runtime._service)


if __name__ == "__main__":
    unittest.main()
