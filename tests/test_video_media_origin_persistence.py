import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.database import Database
from src.services import generation_handler as gh
from src.services.generation_handler import GenerationHandler


class VideoMediaOriginPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_origins = dict(gh._VIDEO_MEDIA_ORIGINS)
        gh._VIDEO_MEDIA_ORIGINS.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_flow.db")
        self.db = Database(db_path=self.db_path, pool_connections=False)
        await self.db.init_db()

    async def asyncTearDown(self):
        gh._VIDEO_MEDIA_ORIGINS.clear()
        gh._VIDEO_MEDIA_ORIGINS.update(self._orig_origins)
        self._tmpdir.cleanup()

    async def test_database_upsert_and_reload_across_restart(self):
        await self.db.upsert_video_media_origin("media-1", 3, "proj-aaa")
        self.assertEqual(
            await self.db.get_video_media_origin("media-1"),
            (3, "proj-aaa"),
        )

        # Update existing entry in place
        await self.db.upsert_video_media_origin("media-1", 7, "proj-bbb")

        # Open a brand-new Database handle against the same SQLite file (simulating restart)
        reopened = Database(db_path=self.db_path, pool_connections=False)
        await reopened.init_db()
        self.assertEqual(
            await reopened.get_video_media_origin("media-1"),
            (7, "proj-bbb"),
        )
        self.assertIsNone(await reopened.get_video_media_origin("missing-id"))

    async def test_database_prunes_oldest_entries_beyond_max_entries(self):
        for idx in range(5):
            await self.db.upsert_video_media_origin(
                f"media-{idx}",
                idx + 1,
                f"proj-{idx}",
                max_entries=3,
            )
            await asyncio.sleep(0.005)

        self.assertIsNone(await self.db.get_video_media_origin("media-0"))
        self.assertIsNone(await self.db.get_video_media_origin("media-1"))
        self.assertEqual(await self.db.get_video_media_origin("media-2"), (3, "proj-2"))
        self.assertEqual(await self.db.get_video_media_origin("media-3"), (4, "proj-3"))
        self.assertEqual(await self.db.get_video_media_origin("media-4"), (5, "proj-4"))

    async def test_handler_recovers_origin_from_db_after_memory_clear(self):
        handler = GenerationHandler(
            flow_client=SimpleNamespace(),
            token_manager=SimpleNamespace(),
            load_balancer=SimpleNamespace(),
            db=self.db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )

        await handler._record_video_media_origin("vid-xyz", 1, "proj-origin-1")
        self.assertEqual(gh._VIDEO_MEDIA_ORIGINS.get("vid-xyz"), (1, "proj-origin-1"))

        # Simulate process restart by wiping the in-memory cache
        gh._VIDEO_MEDIA_ORIGINS.clear()
        self.assertNotIn("vid-xyz", gh._VIDEO_MEDIA_ORIGINS)

        origin = await handler._get_video_media_origin("vid-xyz")
        self.assertEqual(origin, (1, "proj-origin-1"))
        # L1 cache should be re-warmed on DB hit
        self.assertEqual(gh._VIDEO_MEDIA_ORIGINS.get("vid-xyz"), (1, "proj-origin-1"))

    async def test_handler_gracefully_handles_db_errors(self):
        broken_db = SimpleNamespace(
            upsert_video_media_origin=AsyncMock(side_effect=RuntimeError("db locked")),
            get_video_media_origin=AsyncMock(side_effect=RuntimeError("db locked")),
        )
        handler = GenerationHandler(
            flow_client=SimpleNamespace(),
            token_manager=SimpleNamespace(),
            load_balancer=SimpleNamespace(),
            db=broken_db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )

        await handler._record_video_media_origin("vid-mem", 2, "proj-mem")
        self.assertEqual(await handler._get_video_media_origin("vid-mem"), (2, "proj-mem"))

        gh._VIDEO_MEDIA_ORIGINS.clear()
        self.assertIsNone(await handler._get_video_media_origin("vid-mem"))

    async def test_extend_flow_uses_persisted_origin_for_token_and_project_after_restart(self):
        await self.db.upsert_video_media_origin("media-ext-1", 3, "proj-original-3")
        gh._VIDEO_MEDIA_ORIGINS.clear()

        captured = {}

        async def select_token(**kwargs):
            captured["select_kwargs"] = kwargs
            return SimpleNamespace(
                id=3,
                email="video-owner@example.com",
                is_active=True,
                credits=25000,
                user_paygate_tier="PAYGATE_TIER_TWO",
                current_project_id="proj-default-3",
            )

        async def ensure_project_exists(token_id):
            captured["ensure_token_id"] = token_id
            return "proj-default-3"

        async def fake_handle_video_generation(
            token,
            project_id,
            model_config,
            prompt,
            images,
            stream,
            response_state,
            generation_result,
            **kwargs,
        ):
            captured["video_token_id"] = token.id
            captured["video_project_id"] = project_id
            captured["video_media_id"] = kwargs.get("video_media_id")
            generation_result["success"] = True
            yield '{"ok": true}'

        flow_client = SimpleNamespace(
            prefill_remote_browser_pool=AsyncMock(return_value=None),
        )
        token_manager = SimpleNamespace(
            ensure_project_exists=AsyncMock(side_effect=ensure_project_exists),
            ensure_valid_token=AsyncMock(side_effect=lambda t: t),
            record_error=AsyncMock(return_value=None),
            record_usage=AsyncMock(return_value=None),
            record_success=AsyncMock(return_value=None),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(side_effect=select_token),
            release_pending=AsyncMock(return_value=None),
            clear_quota_cooldown=lambda *args, **kwargs: None,
        )
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=self.db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )
        handler._handle_video_generation = fake_handle_video_generation
        handler._update_request_log_progress = AsyncMock(return_value=None)
        handler._create_request_log_placeholder = AsyncMock(return_value={})

        chunks = []
        async for chunk in handler.handle_generation(
            model="veo-3.1-fast-extend",
            prompt="continue panning left",
            images=None,
            stream=False,
            video_media_id="media-ext-1",
        ):
            chunks.append(chunk)

        self.assertEqual(chunks, ['{"ok": true}'])
        self.assertEqual(captured["select_kwargs"].get("preferred_token_id"), 3)
        self.assertEqual(captured["video_token_id"], 3)
        self.assertEqual(captured["video_project_id"], "proj-original-3")
        self.assertEqual(captured["video_media_id"], "media-ext-1")


if __name__ == "__main__":
    unittest.main()
