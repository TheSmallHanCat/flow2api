"""Regression tests for daemon aiosqlite threads and cross-loop pool teardown."""

import asyncio
import os
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
