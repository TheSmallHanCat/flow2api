import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from src.core.database import Database
from src.services.flow_current import CurrentFlowClientMixin
from src.services.flow_frontend import FlowFrontendMixin


class _DummyFlowClient(CurrentFlowClientMixin, FlowFrontendMixin):
    def __init__(self, db=None):
        self.db = db
        self._current_rpc = AsyncMock()

    def _get_runtime_config(self):
        class _Cfg:
            flow_image_request_timeout = 90
        return _Cfg()


class MediaOriginsAndCropTests(unittest.TestCase):
    def test_media_origin_persists_in_sqlite_and_survives_new_client(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                db = Database(db_path=str(Path(tmp) / "flow.db"))
                await db.init_db()
                c1 = _DummyFlowClient(db=db)
                await c1.record_media_origin(
                    "11111111-1111-4111-8111-111111111111",
                    token_id=7,
                    project_id="proj-abc",
                    source="generate",
                )
                # Fresh client instance with empty LRU should still hit SQLite
                c2 = _DummyFlowClient(db=db)
                found = await c2.lookup_media_origin("11111111-1111-4111-8111-111111111111")
                self.assertIsNotNone(found)
                self.assertEqual(found["token_id"], 7)
                self.assertEqual(found["project_id"], "proj-abc")
                self.assertEqual(found["source"], "generate")

        asyncio.run(_run())

    def test_get_media_retries_transient_not_found(self):
        async def _run():
            client = _DummyFlowClient()
            client._current_rpc.side_effect = [
                RuntimeError("Flow RPC as29s failed: code=[5] NOT_FOUND"),
                ["https://flow-content.google/image/final.png", "proj-1"],
            ]
            res = await client.get_media(
                "at",
                "22222222-2222-4222-8222-222222222222",
                project_id="proj-1",
                max_attempts=3,
                retry_delays=(0.0, 0.0),
            )
            self.assertEqual(client._current_rpc.await_count, 2)
            self.assertEqual(
                res["image"]["generatedImage"]["fifeUrl"],
                "https://flow-content.google/image/final.png",
            )

        asyncio.run(_run())

    def test_crop_image_validates_bounds_and_records_origin(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                db = Database(db_path=str(Path(tmp) / "flow.db"))
                await db.init_db()
                client = _DummyFlowClient(db=db)
                with self.assertRaises(ValueError):
                    await client.crop_image("at", "proj-1", "src-1", 0.5, 0.0, 0.2, 1.0)

                new_id = "33333333-3333-4333-8333-333333333333"
                client._current_rpc.side_effect = [
                    [[new_id]],
                    ["https://flow-content.google/image/cropped.png", "proj-1"],
                ]
                out = await client.crop_image(
                    "at",
                    "proj-1",
                    "11111111-1111-4111-8111-111111111111",
                    0.1,
                    0.2,
                    0.8,
                    0.9,
                    token_id=4,
                )
                self.assertEqual(out["mediaId"], new_id)
                self.assertEqual(out["url"], "https://flow-content.google/image/cropped.png")
                self.assertEqual(out["frontendRpc"], "sAVZzc+as29s")
                origin = await db.get_media_origin(new_id)
                self.assertIsNotNone(origin)
                self.assertEqual(origin["token_id"], 4)
                self.assertEqual(origin["source"], "crop")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
