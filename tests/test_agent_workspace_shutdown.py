"""沙箱宿主退出阶段的受控进程回归。"""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.agent.errors import ToolPipelineError
from app.agent.kernel import sandbox
from app.agent.kernel.capabilities import ToolCatalog
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.state_types import CancellationToken, SessionBusyError
from app.agent.kernel.tool_calls import ToolCallContext


class SupervisorStub:
    def __init__(self):
        self.returncode: int | None = None
        self.started = asyncio.Event()
        self.exited = asyncio.Event()
        self.wait_ended = asyncio.Event()
        self.wait = AsyncMock(side_effect=self._wait)
        self.terminate = Mock()
        self.kill = Mock()

    async def _wait(self):
        self.started.set()
        try:
            await self.exited.wait()
            return self.returncode
        finally:
            self.wait_ended.set()

    def exit(self, code):
        self.returncode = code
        self.exited.set()


class WorkspaceShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mf-host-shutdown-")))
        self.enterContext(patch.object(sandbox, "get_runtime_paths", return_value=SimpleNamespace(
            data_dir=directory, runtime_dir=directory / "runtime",
        )))
        self.enterContext(patch.object(sandbox, "workspace_unavailable_reason", return_value=""))
        self.root, self.lock = sandbox._workspace_location("o", "s")
        store = InMemorySessionStateStore()
        self.pipeline = ToolPipeline(catalog=ToolCatalog(), state_store=store)
        self.pipeline.catalog.register(sandbox.run_code_tool(self.pipeline))
        lease, _ = await store.begin_turn(owner="o", session_id="s", request_id="shutdown")
        self.context = ToolCallContext(owner="o", session_id="s", request_id="shutdown", turn_id=lease.turn_id,
                                       lease=lease, cancellation=CancellationToken(), report_progress=AsyncMock())
        self.supervisor = SupervisorStub()
        self.real_launch = asyncio.create_subprocess_exec

        async def launch(*_, stdout, **_options):
            stdout.write("节目目录\n".encode())
            return self.supervisor

        self.launch = self.enterContext(patch.object(sandbox.asyncio, "create_subprocess_exec", side_effect=launch))

    def start_run(self, **options):
        async def execute():
            self.assertTrue(self.lock.acquire(blocking=False))
            try:
                return await sandbox._execute(self.root, {"code": "print('节目目录')", **options},
                                              self.context, self.pipeline, lock_fd=self.lock.fileno_for_child())
            finally:
                self.lock.release()

        task = asyncio.create_task(execute())

        async def finish_stub():
            self.supervisor.exit(0)
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(finish_stub)
        return task

    async def run_to_result(self, **options):
        task = self.start_run(**options)
        done, _ = await asyncio.wait((task,), timeout=2)
        self.assertIn(task, done, "宿主未结束退出阶段")
        return task.result()

    def assert_ipc_closed(self, rpc, *, removed=True):
        for fd in (rpc.requests_fd, rpc.responses_fd):
            with self.assertRaises(OSError) as closed:
                os.fstat(fd)
            self.assertEqual(closed.exception.errno, errno.EBADF)
        for name in ("mf-requests", "mf-responses"):
            self.assertEqual((self.root / "run" / name).exists(), not removed)

    async def assert_workspace_busy(self):
        with self.assertRaises(ToolPipelineError) as busy:
            await sandbox.run_code(self.pipeline, {"code": "print('next')"}, self.context)
        self.assertEqual(busy.exception.code, "workspace_busy")
        with patch.object(sandbox, "time", SimpleNamespace(monotonic=Mock(side_effect=(0, 5)))), \
             self.assertRaises(SessionBusyError):
            sandbox.clear_workspace(owner="o", session_id="s")

    async def test_normal_exit_uses_one_waiter_and_no_signals(self):
        self.supervisor.exit(0)
        data, rpc = await self.run_to_result()

        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["stdout"], "节目目录\n")
        self.assertNotIn("error", data)
        self.supervisor.wait.assert_awaited_once()
        self.supervisor.terminate.assert_not_called()
        self.supervisor.kill.assert_not_called()
        self.assert_ipc_closed(rpc)

    async def test_spawn_failure_still_closes_ipc(self):
        self.launch.side_effect = OSError("supervisor failed to start")
        data, rpc = await self.run_to_result()

        self.assertIsNone(data["exit_code"])
        self.assertEqual(data["error"], {"code": "workspace_io_error", "message": "supervisor failed to start"})
        self.supervisor.wait.assert_not_awaited()
        self.assert_ipc_closed(rpc)

    async def test_exit_during_term_signal_keeps_original_poll_error_and_closes_ipc(self):
        def terminate():
            self.supervisor.exit(0)
            raise ProcessLookupError

        self.supervisor.terminate.side_effect = terminate
        with patch.object(sandbox._SDKRequests, "poll", side_effect=OSError("poll failed")):
            data, rpc = await self.run_to_result()

        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["error"], {"code": "workspace_io_error", "message": "poll failed"})
        self.supervisor.wait.assert_awaited_once()
        self.supervisor.terminate.assert_called_once()
        self.supervisor.kill.assert_not_called()
        self.assert_ipc_closed(rpc)

    async def test_poll_failure_escalates_to_kill_with_the_same_waiter(self):
        def kill():
            self.supervisor.terminate.assert_called_once()
            self.supervisor.exit(-9)

        self.supervisor.kill.side_effect = kill
        with patch.object(sandbox, "_SUPERVISOR_TERM_GRACE_SECONDS", 0, create=True), \
             patch.object(sandbox._SDKRequests, "poll", side_effect=OSError("poll failed")):
            data, rpc = await self.run_to_result()

        self.assertEqual(data["exit_code"], -9)
        self.assertEqual(data["error"]["message"], "poll failed")
        self.supervisor.kill.assert_called_once()
        self.supervisor.wait.assert_awaited_once()
        self.assert_ipc_closed(rpc)

    @unittest.skipUnless(sys.platform == "linux", "需要 Linux flock 与 pass_fds")
    async def test_unconfirmed_exit_keeps_ipc_and_lock_until_supervisor_exits(self):
        name = "a" * 32 + ".json"
        request = self.root / "run/mf-requests" / name
        response = self.root / "run/mf-responses" / name
        call = {"ok": True}

        async def ready(rpc):
            request.write_text("{}", encoding="utf-8")
            response.write_text("{}", encoding="utf-8")
            rpc.completed_responses.append((name, call))
            rpc.stop_ready.set()
            await asyncio.Future()

        children = []
        original_launch = self.launch.side_effect

        async def launch(*_, pass_fds, **_options):
            fd, = pass_fds
            child = await self.real_launch(
                sys.executable, "-I", "-S", "-B", "-c",
                "import os, sys; os.fstat(int(sys.argv[1])); sys.stdin.buffer.read(1)", str(fd),
                stdin=asyncio.subprocess.PIPE, pass_fds=pass_fds,
            )
            children.append(child)
            return self.supervisor

        async def close_children():
            for child in children:
                if child.returncode is None:
                    await asyncio.wait_for(child.communicate(), 2)
                self.assertEqual(child.returncode, 0)

        self.addAsyncCleanup(close_children)
        self.launch.side_effect = launch
        with patch.object(sandbox, "_SUPERVISOR_TERM_GRACE_SECONDS", 0), \
             patch.object(sandbox, "_SUPERVISOR_KILL_GRACE_SECONDS", 0), \
             patch.object(sandbox._SDKRequests, "poll", new=ready):
            data, rpc = await self.run_to_result()

        self.assertIsNone(data["exit_code"])
        self.assertEqual(data["error"]["code"], "workspace_io_error")
        self.assertIn("仍未确认", data["error"]["message"])
        self.supervisor.terminate.assert_called_once()
        self.supervisor.kill.assert_called_once()
        self.supervisor.wait.assert_awaited_once()
        self.assertTrue(self.supervisor.wait_ended.is_set())
        self.assert_ipc_closed(rpc, removed=False)
        await self.assert_workspace_busy()
        self.assertTrue(request.exists())
        self.assertTrue(response.exists())
        self.assertNotIn("response_path", call)

        await close_children()
        self.launch.side_effect = original_launch
        self.supervisor.exit(0)
        result = await sandbox.run_code(self.pipeline, {"code": "print('next')"}, self.context)
        self.assertEqual(result.outcome.public_content["status"], "success")
        self.assertFalse(request.exists())
        self.assertFalse(response.exists())
        sandbox.clear_workspace(owner="o", session_id="s")
        self.assertFalse(self.root.exists())

    async def test_cancelled_preparation_keeps_workspace_locked_until_thread_finishes(self):
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        prepare = sandbox._prepare_workspace

        def blocked_prepare(root):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise RuntimeError("test did not release preparation")
            prepare(root)

        with patch.object(sandbox, "_prepare_workspace", new=blocked_prepare):
            task = asyncio.create_task(sandbox.run_code(self.pipeline, {"code": "print('cancel')"}, self.context))
            try:
                await asyncio.wait_for(started.wait(), 2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(task.done())
                await self.assert_workspace_busy()
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        self.launch.assert_not_awaited()
        with self.assertRaises(asyncio.CancelledError):
            task.result()
        self.assertTrue(self.root.is_dir())
        sandbox.clear_workspace(owner="o", session_id="s")
        self.assertFalse(self.root.exists())

    async def test_cancellation_during_spawn_still_reaps_the_supervisor(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def paused_launch(*_, **_options):
            started.set()
            await release.wait()
            return self.supervisor

        self.launch.side_effect = paused_launch
        self.supervisor.terminate.side_effect = lambda: self.supervisor.exit(143)
        task = self.start_run()
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.assertTrue((self.root / "run/mf-requests").is_dir())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.supervisor.terminate.assert_called_once()
        self.supervisor.kill.assert_not_called()
        self.assertFalse((self.root / "run/mf-requests").exists())

    async def test_host_watchdog_is_distinct_from_command_timeout(self):
        # 模拟监督进程只在宿主发信号后才递交其命令超时退出码。
        self.supervisor.terminate.side_effect = lambda: self.supervisor.exit(124)
        with patch.object(sandbox, "_SUPERVISOR_WALL_GRACE_SECONDS", 0):
            data, rpc = await self.run_to_result(timeout_seconds=0.01)

        self.assertEqual(data["exit_code"], 124)
        self.assertFalse(data["timed_out"])
        self.assertEqual(data["error"]["code"], "workspace_supervisor_timeout")
        self.supervisor.terminate.assert_called_once()
        self.supervisor.kill.assert_not_called()
        self.assert_ipc_closed(rpc)

    async def test_cancellation_during_reaping_and_ipc_close_waits_for_both(self):
        term_sent, close_started, close_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.supervisor.terminate.side_effect = term_sent.set
        close = sandbox._SDKRequests.close
        closing = []

        async def pause_close(rpc):
            closing.append(rpc)
            close_started.set()
            await close_release.wait()
            return await close(rpc)

        with patch.object(sandbox._SDKRequests, "close", new=pause_close):
            task = self.start_run()
            try:
                await asyncio.wait_for(self.supervisor.started.wait(), 2)
                task.cancel()
                await asyncio.wait_for(term_sent.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.supervisor.exit(143)
                await asyncio.wait_for(close_started.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                close_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)

        self.supervisor.terminate.assert_called_once()
        self.supervisor.kill.assert_not_called()
        self.supervisor.wait.assert_awaited_once()
        self.assertEqual(len(closing), 1)
        self.assert_ipc_closed(closing[0])

    async def test_workspace_text_and_client_use_utf8_with_an_ascii_default(self):
        read_text, write_text = Path.read_text, Path.write_text

        def read_with_ascii_default(path, *args, **kwargs):
            kwargs.setdefault("encoding", "ascii")
            return read_text(path, *args, **kwargs)

        def write_with_ascii_default(path, *args, **kwargs):
            kwargs.setdefault("encoding", "ascii")
            return write_text(path, *args, **kwargs)

        self.supervisor.exit(0)
        with patch.object(Path, "read_text", new=read_with_ascii_default), \
             patch.object(Path, "write_text", new=write_with_ascii_default):
            sandbox.run_code_tool(self.pipeline)
            data, _ = await self.run_to_result()
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual((self.root / "run/code.py").read_bytes(), "print('节目目录')".encode())

        argument = self.root / "item.json"
        argument.write_text('{"title": "节目目录"}', encoding="utf-8")
        expected = {"title": "节目目录"}
        program = ("import sys; sys.path.insert(0, sys.argv[1]); import mf; "
                   "assert not sys.flags.utf8_mode; "
                   f"assert mf._json_argument('@' + sys.argv[2]) == {expected!a}")
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-S", "-B", "-c", program, str(self.root / "opt/mf"), str(argument)],
            env={"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
            capture_output=True, encoding="utf-8", errors="replace", timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
