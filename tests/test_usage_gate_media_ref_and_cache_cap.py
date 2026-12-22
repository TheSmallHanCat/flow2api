import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from src.api.routes import _load_flow_tool_image_bytes, _sniff_image_mime
from src.core.database import Database
from src.core.models import RequestLog
from src.services.file_cache import FileCache
from src.services.generation_gate import (
    ImageGenerationGate,
    ImageGenerationGateTimeoutError,
)


class UsageGateMediaRefAndCacheCapTests(unittest.TestCase):
    def test_generation_gate_fifo_and_cancellation_handoff(self):
        async def _run():
            gate = ImageGenerationGate(max_concurrency=1, default_timeout=2.0)
            order = []
            release_first = asyncio.Event()
            first_entered = asyncio.Event()

            async def worker(label: str, hold: bool = False):
                async with gate.acquire():
                    order.append(label)
                    if hold:
                        first_entered.set()
                        await release_first.wait()

            t1 = asyncio.create_task(worker("first", hold=True))
            await first_entered.wait()
            t2 = asyncio.create_task(worker("second"))
            t3 = asyncio.create_task(worker("third"))
            await asyncio.sleep(0.02)
            # Cancel second while queued; third must still get the slot cleanly
            t2.cancel()
            try:
                await t2
            except asyncio.CancelledError:
                pass
            release_first.set()
            await asyncio.gather(t1, t3)
            self.assertEqual(order, ["first", "third"])
            st = gate.stats()
            self.assertEqual(st["active"], 0)
            self.assertEqual(st["queued"], 0)
            self.assertEqual(st["total_cancelled"], 1)

        asyncio.run(_run())

    def test_generation_gate_timeout(self):
        async def _run():
            gate = ImageGenerationGate(max_concurrency=1, default_timeout=0.05)
            async with gate.acquire():
                with self.assertRaises(ImageGenerationGateTimeoutError):
                    async with gate.acquire(timeout=0.05):
                        pass
            self.assertEqual(gate.stats()["total_timeouts"], 1)
            self.assertEqual(gate.stats()["active"], 0)

        asyncio.run(_run())

    def test_file_cache_size_cap_evicts_oldest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            f1 = d / "old.bin"
            f2 = d / "mid.bin"
            f3 = d / "new.bin"
            f1.write_bytes(b"a" * 100)
            f2.write_bytes(b"b" * 100)
            f3.write_bytes(b"c" * 100)
            os.utime(f1, (1000, 1000))
            os.utime(f2, (2000, 2000))
            os.utime(f3, (3000, 3000))

            removed = FileCache._enforce_size_cap_sync(d, max_bytes=150)
            self.assertEqual(removed, 2)
            self.assertFalse(f1.exists())
            self.assertFalse(f2.exists())
            self.assertTrue(f3.exists())

    def test_today_usage_summary_aggregates_request_logs(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                db = Database(db_path=str(Path(tmp) / "flow.db"))
                await db.init_db()
                await db.add_request_log(
                    RequestLog(
                        token_id=None,
                        operation="flow_segments",
                        request_body="{}",
                        response_body="{}",
                        status_code=200,
                        duration=1.2,
                    )
                )
                await db.add_request_log(
                    RequestLog(
                        token_id=None,
                        operation="flow_segments",
                        request_body="{}",
                        response_body="{}",
                        status_code=500,
                        duration=0.4,
                    )
                )
                summary = await db.get_today_usage_summary()
                self.assertEqual(summary["total"], 2)
                self.assertEqual(summary["succeeded"], 1)
                self.assertEqual(summary["failed"], 1)
                self.assertEqual(
                    summary["by_operation"]["flow_segments"],
                    {"total": 2, "succeeded": 1, "failed": 1},
                )

        asyncio.run(_run())

    def test_ref_media_store_resolution_and_mime_sniff(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        self.assertEqual(_sniff_image_mime(png_bytes), "image/png")
        import hashlib

        sha = hashlib.sha256(png_bytes).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("FLOW2API_MEDIA_UPLOADS_DIR")
            os.environ["FLOW2API_MEDIA_UPLOADS_DIR"] = tmp
            try:
                (Path(tmp) / f"{sha}.bin").write_bytes(png_bytes)
                loaded = asyncio.run(_load_flow_tool_image_bytes(f"ref://{sha}"))
                self.assertEqual(loaded, png_bytes)
            finally:
                if old_env is None:
                    os.environ.pop("FLOW2API_MEDIA_UPLOADS_DIR", None)
                else:
                    os.environ["FLOW2API_MEDIA_UPLOADS_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
