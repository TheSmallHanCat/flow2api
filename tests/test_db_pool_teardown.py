"""Regression tests for daemon aiosqlite threads and cross-loop pool teardown."""

import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from src.core.database import Database, _DetachedCloseFuture


class TestDatabasePoolThreadTeardown(unittest.TestCase):
    def test_pooled_connections_are_daemon_and_process_exits_without_explicit_close(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "exit_no_close.db")
            script = (
                "import asyncio\n"
                "from src.core.database import Database\n"
                "async def main():\n"
                f"    db = Database(db_path={db_path!r}, pool_connections=True)\n"
                "    await db.init_db()\n"
                "    await db.get_all_tokens()\n"
                "    assert db._write_conn is not None and db._write_conn.daemon is True\n"
                "    assert db._read_pool is not None and not db._read_pool.empty()\n"
                "    reader = db._read_pool.get_nowait()\n"
                "    assert reader.daemon is True\n"
                "    db._read_pool.put_nowait(reader)\n"
                "asyncio.run(main())\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Expected clean exit without hanging on aiosqlite threads; stderr={proc.stderr}",
            )

    def test_loop_change_and_cross_loop_close_reap_previous_aiosqlite_threads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "multi_loop.db")
            db = Database(db_path=db_path, pool_connections=True)

            async def use_pool():
                await db.init_db()
                await db.get_all_tokens()
                write_conn = db._write_conn
                read_conns = []
                if db._read_pool is not None:
                    while not db._read_pool.empty():
                        read_conns.append(db._read_pool.get_nowait())
                    for conn in read_conns:
                        db._read_pool.put_nowait(conn)
                return write_conn, read_conns

            write_1, reads_1 = asyncio.run(use_pool())
            self.assertIsNotNone(write_1)
            self.assertTrue(write_1.is_alive())
            self.assertTrue(all(c.is_alive() for c in reads_1))

            # Second asyncio.run() switches event loops: previous loop's worker threads must be reaped.
            write_2, reads_2 = asyncio.run(use_pool())
            self.assertFalse(write_1.is_alive())
            for conn in reads_1:
                self.assertFalse(conn.is_alive())
            self.assertIsNotNone(write_2)
            self.assertTrue(write_2.is_alive())

            # Closing from a third loop must still reap write_2 and reads_2 synchronously.
            asyncio.run(db.close())
            self.assertFalse(write_2.is_alive())
            for conn in reads_2:
                self.assertFalse(conn.is_alive())

    def test_closed_loop_pending_future_drained_and_raw_conn_closed_on_worker_thread(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "pending_closed_future.db")
            db = Database(db_path=db_path, pool_connections=True)

            async def use_pool():
                await db.init_db()
                await db.get_all_tokens()
                return db._write_conn

            write_1 = asyncio.run(use_pool())
            self.assertIsNotNone(write_1)
            raw_conn = write_1._connection
            self.assertIsNotNone(raw_conn)

            # Hold the worker thread inside an in-flight callable so a closed-loop
            # future sits deterministically queued in write_1._tx before loop switch.
            worker_started = threading.Event()
            release_worker = threading.Event()
            seen_connection_before_close = []

            def _hold_worker():
                worker_started.set()
                release_worker.wait(timeout=5.0)
                # Caller thread must NOT have cleared _connection while worker is alive.
                seen_connection_before_close.append(write_1._connection)
                return None

            write_1._tx.put_nowait((_DetachedCloseFuture(), _hold_worker))
            self.assertTrue(worker_started.wait(timeout=2.0))

            closed_loop = asyncio.new_event_loop()
            stale_future = closed_loop.create_future()
            closed_loop.close()
            stale_fn_ran = []
            write_1._tx.put_nowait((stale_future, lambda: stale_fn_ran.append(True)))

            orig_stop = write_1._stop_running

            def _stop_and_release():
                # _connection must still be intact before the worker runs _close_on_worker.
                self.assertIs(write_1._connection, raw_conn)
                orig_stop()
                release_worker.set()

            write_1._stop_running = _stop_and_release

            try:
                write_2 = asyncio.run(use_pool())
                self.assertFalse(write_1.is_alive())
                self.assertEqual(stale_fn_ran, [])
                self.assertEqual(seen_connection_before_close, [raw_conn])
                self.assertIsNone(write_1._connection)
                with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                    _ = raw_conn.in_transaction
                self.assertIsNotNone(write_2)
                self.assertTrue(write_2.is_alive())
            finally:
                release_worker.set()
                asyncio.run(db.close())

    def test_cross_loop_teardown_and_close_do_not_block_new_event_loop(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "nonblocking_teardown.db")
            db = Database(db_path=db_path, pool_connections=True)

            async def use_pool():
                await db.init_db()
                await db.get_all_tokens()
                return db._write_conn

            write_1 = asyncio.run(use_pool())
            self.assertIsNotNone(write_1)

            worker_started = threading.Event()
            release_worker = threading.Event()

            def _hold_worker():
                worker_started.set()
                release_worker.wait(timeout=2.0)

            write_1._tx.put_nowait((_DetachedCloseFuture(), _hold_worker))
            self.assertTrue(worker_started.wait(timeout=2.0))

            async def switch_loop_concurrently():
                ticks = 0

                async def ticker():
                    nonlocal ticks
                    while not release_worker.is_set():
                        ticks += 1
                        if ticks >= 3:
                            release_worker.set()
                            break
                        await asyncio.sleep(0.01)

                tick_task = asyncio.create_task(ticker())
                await db.init_db()
                await tick_task
                return ticks, db._write_conn

            try:
                ticks, write_2 = asyncio.run(switch_loop_concurrently())
                self.assertGreaterEqual(ticks, 3)
                self.assertFalse(write_1.is_alive())
                self.assertIsNotNone(write_2)
                self.assertTrue(write_2.is_alive())

                # Also verify cross-loop close() offloads blocking join via asyncio.to_thread.
                worker_started_2 = threading.Event()
                release_worker_2 = threading.Event()
                write_2._tx.put_nowait(
                    (
                        _DetachedCloseFuture(),
                        lambda: (worker_started_2.set(), release_worker_2.wait(timeout=2.0)),
                    )
                )
                self.assertTrue(worker_started_2.wait(timeout=2.0))

                async def close_concurrently():
                    close_ticks = 0

                    async def ticker2():
                        nonlocal close_ticks
                        while not release_worker_2.is_set():
                            close_ticks += 1
                            if close_ticks >= 3:
                                release_worker_2.set()
                                break
                            await asyncio.sleep(0.01)

                    t2 = asyncio.create_task(ticker2())
                    await db.close()
                    await t2
                    return close_ticks

                close_ticks = asyncio.run(close_concurrently())
                self.assertGreaterEqual(close_ticks, 3)
                self.assertFalse(write_2.is_alive())
            finally:
                release_worker.set()
                asyncio.run(db.close())


if __name__ == "__main__":
    unittest.main()
