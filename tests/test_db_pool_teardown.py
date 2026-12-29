"""Regression tests for daemon aiosqlite threads and cross-loop pool teardown."""

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from src.core.database import Database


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
            for conn in [write_1, *reads_1]:
                conn.join(timeout=1)
                self.assertFalse(conn.is_alive())
            self.assertIsNotNone(write_2)
            self.assertTrue(write_2.is_alive())

            # close() signals the workers to exit after closing their SQLite handles.
            asyncio.run(db.close())
            for conn in [write_2, *reads_2]:
                conn.join(timeout=1)
                self.assertFalse(conn.is_alive())

    def test_foreign_loop_read_preserves_active_transaction(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(os.path.join(tmpdir, "active.db"), pool_connections=True)

            async def run():
                try:
                    await db.init_db()
                    async with db._connect(write=True) as tx:
                        await tx.execute("BEGIN")
                        self.assertEqual(await asyncio.to_thread(asyncio.run, db.get_all_tokens()), [])
                        await tx.commit()
                        self.assertIs(db._write_conn, tx)
                finally:
                    await db.close()

            asyncio.run(run())

    def test_foreign_loop_write_uses_separate_connection_and_cannot_close_pool(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(os.path.join(tmpdir, "write.db"), pool_connections=True)

            async def foreign_write():
                async with db._connect(write=True) as other:
                    self.assertIsNot(other, db._write_conn)
                    await other.execute("CREATE TABLE external_write (id INTEGER)")
                    await other.commit()
                with self.assertRaisesRegex(RuntimeError, "another event loop"):
                    await db.close()

            async def run():
                try:
                    await db.init_db()
                    async with db._connect(write=True) as tx:
                        await asyncio.to_thread(asyncio.run, asyncio.wait_for(foreign_write(), 3))
                        self.assertTrue(await db._table_exists(tx, "external_write"))
                finally:
                    await db.close()

            asyncio.run(run())

    def test_cancelled_query_is_not_reused_while_sqlite_is_still_running(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(os.path.join(tmpdir, "cancel.db"), pool_connections=True)
            started, release = threading.Event(), threading.Event()

            def wait_for_cancel():
                started.set()
                return release.wait(timeout=3)

            async def query():
                async with db._connect() as conn:
                    await conn.create_function("wait_for_cancel", 0, wait_for_cancel)
                    await conn.execute("SELECT wait_for_cancel()")

            async def run():
                try:
                    await db.init_db()
                    task = asyncio.create_task(query())
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    task.cancel()
                    await asyncio.sleep(0)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertTrue(db._read_pool.empty())
                    self.assertEqual(await db.get_all_tokens(), [])
                finally:
                    release.set()
                    await db.close()

            asyncio.run(run())

    def test_memory_database_reuses_writer_for_reads(self):
        db = Database(":memory:")

        async def run():
            try:
                await db.init_db()
                with self.assertRaisesRegex(RuntimeError, "in-memory database"):
                    await asyncio.to_thread(asyncio.run, db.get_all_tokens())
                self.assertEqual(await db.get_all_tokens(), [])
                async with db._connect() as reader:
                    self.assertIs(reader, db._write_conn)
            finally:
                await db.close()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
