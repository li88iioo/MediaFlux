from __future__ import annotations

import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.modules.process_lock import CrossProcessLock
from app.modules.qb_control import qb_control_write_lease


def _try_lock(directory: str, queue, shared: bool = False) -> None:
    lock = CrossProcessLock("shared", directory=directory, shared=shared)
    acquired = lock.acquire(blocking=False)
    queue.put(acquired)
    if acquired:
        lock.release()


class CrossProcessLockTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "需要 Linux flock 与 pass_fds")
    def test_passed_lock_releases_only_after_the_child_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            owner = CrossProcessLock("shared", directory=temp_dir)
            contender = CrossProcessLock("shared", directory=temp_dir)
            self.assertTrue(owner.acquire(blocking=False))
            try:
                fd = owner.fileno_for_child()
                self.assertFalse(os.get_inheritable(fd))
                child = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-B", "-c",
                     "import os, sys; os.fstat(int(sys.argv[1])); sys.stdin.buffer.read(1)", str(fd)],
                    stdin=subprocess.PIPE, pass_fds=(fd,),
                )
            finally:
                owner.release()
            with child:
                try:
                    self.assertFalse(contender.acquire(blocking=False))
                finally:
                    child.communicate(timeout=3)
                self.assertEqual(child.returncode, 0)
            self.assertTrue(contender.acquire(blocking=False))
            contender.release()

    def test_nonblocking_lock_rejects_same_process_contender(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            first = CrossProcessLock("shared", directory=temp_dir)
            second = CrossProcessLock("shared", directory=temp_dir)
            self.assertTrue(first.acquire(blocking=False))
            try:
                self.assertFalse(second.acquire(blocking=False))
            finally:
                first.release()
            self.assertTrue(second.acquire(blocking=False))
            second.release()

    def test_qb_control_lease_blocks_same_cross_process_writer(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            shared = CrossProcessLock("qb-control-write", directory=temp_dir)
            contender = CrossProcessLock("qb-control-write", directory=temp_dir)
            with patch("app.modules.qb_control._QB_CONTROL_WRITE_LOCK", shared):
                with qb_control_write_lease():
                    self.assertFalse(contender.acquire(blocking=False))
                self.assertTrue(contender.acquire(blocking=False))
                contender.release()

    def test_lock_can_be_released_by_worker_thread(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            lock = CrossProcessLock("shared", directory=temp_dir)
            self.assertTrue(lock.acquire(blocking=False))
            worker = threading.Thread(target=lock.release)
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(lock.acquire(blocking=False))
            lock.release()

    def test_interrupt_during_file_lock_does_not_poison_instance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            lock = CrossProcessLock("shared", directory=temp_dir)
            with patch.object(
                lock, "_acquire_file_lock", side_effect=KeyboardInterrupt
            ):
                with self.assertRaises(KeyboardInterrupt):
                    lock.acquire(blocking=False)

            self.assertTrue(lock.acquire(blocking=False))
            lock.release()

    def test_nonblocking_lock_rejects_other_process_contender(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            lock = CrossProcessLock("shared", directory=Path(temp_dir))
            self.assertTrue(lock.acquire(blocking=False))
            ctx = multiprocessing.get_context("spawn")
            queue = ctx.Queue()
            process = ctx.Process(target=_try_lock, args=(temp_dir, queue))
            process.start()
            process.join(timeout=10)
            try:
                self.assertEqual(process.exitcode, 0)
                self.assertFalse(queue.get(timeout=2))
            finally:
                lock.release()

    def test_shared_and_exclusive_modes_use_one_cross_process_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            reader = CrossProcessLock("shared", directory=temp_dir, shared=True)
            writer = CrossProcessLock("shared", directory=temp_dir)
            ctx = multiprocessing.get_context("spawn")

            def try_in_child(*, shared: bool) -> bool:
                queue = ctx.Queue()
                process = ctx.Process(target=_try_lock, args=(temp_dir, queue, shared))
                process.start()
                try:
                    process.join(timeout=10)
                    self.assertEqual(process.exitcode, 0)
                    return queue.get(timeout=2)
                finally:
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=3)
                    queue.close()

            self.assertTrue(reader.acquire(blocking=False))
            try:
                self.assertTrue(try_in_child(shared=True))
                self.assertFalse(try_in_child(shared=False))
            finally:
                reader.release()

            self.assertTrue(writer.acquire(blocking=False))
            try:
                self.assertFalse(try_in_child(shared=True))
            finally:
                writer.release()
