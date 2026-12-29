import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        with patch(
            "src.core.database.time.time",
            side_effect=[1000.0, 1001.0, 1002.0, 1003.0, 1004.0],
        ):
            for idx in range(5):
                await self.db.upsert_video_media_origin(
                    f"media-{idx}",
                    idx + 1,
                    f"proj-{idx}",
                    max_entries=3,
                )

        self.assertIsNone(await self.db.get_video_media_origin("media-0"))
        self.assertIsNone(await self.db.get_video_media_origin("media-1"))
        self.assertEqual(await self.db.get_video_media_origin("media-2"), (3, "proj-2"))
        self.assertEqual(await self.db.get_video_media_origin("media-3"), (4, "proj-3"))
        self.assertEqual(await self.db.get_video_media_origin("media-4"), (5, "proj-4"))

        # Tie-breaker: equal timestamps deterministically evict smaller media_id first
        with patch("src.core.database.time.time", return_value=2000.0):
            await self.db.upsert_video_media_origin("tie-a", 10, "proj-a", max_entries=3)
            await self.db.upsert_video_media_origin("tie-b", 11, "proj-b", max_entries=3)
            await self.db.upsert_video_media_origin("tie-c", 12, "proj-c", max_entries=3)
            await self.db.upsert_video_media_origin("tie-d", 13, "proj-d", max_entries=3)

        self.assertIsNone(await self.db.get_video_media_origin("tie-a"))
        self.assertEqual(await self.db.get_video_media_origin("tie-b"), (11, "proj-b"))
        self.assertEqual(await self.db.get_video_media_origin("tie-c"), (12, "proj-c"))
        self.assertEqual(await self.db.get_video_media_origin("tie-d"), (13, "proj-d"))

    async def test_database_upgrade_existing_db_and_pooled_roundtrip(self):
        upgrade_db_path = str(Path(self._tmpdir.name) / "existing_legacy.db")

        # Create a pre-existing DB without video_media_origins
        conn = sqlite3.connect(upgrade_db_path)
        try:
            conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(db_path=upgrade_db_path, pool_connections=False)
        await upgraded.init_db()

        conn = sqlite3.connect(upgrade_db_path)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
        finally:
            conn.close()

        self.assertIn("video_media_origins", tables)
        self.assertIn("idx_video_media_origins_updated_at_media_id", indexes)
        self.assertNotIn("idx_video_media_origins_updated_at", indexes)

        # Verify pooled connections write/read roundtrip
        pooled = Database(db_path=upgrade_db_path, pool_connections=True)
        try:
            await pooled.init_db()
            await pooled.upsert_video_media_origin("pooled-media-1", 4, "proj-pooled-4")
            self.assertEqual(
                await pooled.get_video_media_origin("pooled-media-1"),
                (4, "proj-pooled-4"),
            )
            await pooled.upsert_video_media_origin("pooled-media-1", 8, "proj-pooled-8")
            self.assertEqual(
                await pooled.get_video_media_origin("pooled-media-1"),
                (8, "proj-pooled-8"),
            )
        finally:
            await pooled.close()

    async def test_l1_cache_eviction_keeps_newest_entries(self):
        with patch.object(gh, "_VIDEO_MEDIA_ORIGINS_MAX", 3):
            for idx in range(5):
                GenerationHandler._cache_video_media_origin(
                    f"l1-{idx}", idx + 1, f"proj-{idx}"
                )

            self.assertEqual(list(gh._VIDEO_MEDIA_ORIGINS.keys()), ["l1-2", "l1-3", "l1-4"])
            self.assertEqual(gh._VIDEO_MEDIA_ORIGINS["l1-4"], (5, "proj-4"))

            # Re-caching an existing key moves it to the newest slot before evicting oldest
            GenerationHandler._cache_video_media_origin("l1-2", 30, "proj-2-new")
            GenerationHandler._cache_video_media_origin("l1-5", 6, "proj-5")

            self.assertEqual(list(gh._VIDEO_MEDIA_ORIGINS.keys()), ["l1-4", "l1-2", "l1-5"])
            self.assertEqual(gh._VIDEO_MEDIA_ORIGINS["l1-2"], (30, "proj-2-new"))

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
            model="omni-1.2-flash-extend",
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

    async def test_extend_flow_warns_and_keeps_selected_project_on_origin_token_mismatch(self):
        await self.db.upsert_video_media_origin("media-ext-mismatch", 3, "proj-original-3")
        gh._VIDEO_MEDIA_ORIGINS.clear()

        captured = {}

        async def select_token(**kwargs):
            captured["select_kwargs"] = kwargs
            return SimpleNamespace(
                id=9,
                email="fallback-owner@example.com",
                is_active=True,
                credits=25000,
                user_paygate_tier="PAYGATE_TIER_TWO",
                current_project_id="proj-default-9",
            )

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
            generation_result["success"] = True
            yield '{"ok": true}'

        handler = GenerationHandler(
            flow_client=SimpleNamespace(
                prefill_remote_browser_pool=AsyncMock(return_value=None),
            ),
            token_manager=SimpleNamespace(
                ensure_project_exists=AsyncMock(return_value="proj-default-9"),
                ensure_valid_token=AsyncMock(side_effect=lambda t: t),
                record_error=AsyncMock(return_value=None),
                record_usage=AsyncMock(return_value=None),
                record_success=AsyncMock(return_value=None),
            ),
            load_balancer=SimpleNamespace(
                select_token=AsyncMock(side_effect=select_token),
                release_pending=AsyncMock(return_value=None),
                clear_quota_cooldown=lambda *args, **kwargs: None,
            ),
            db=self.db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )
        handler._handle_video_generation = fake_handle_video_generation
        handler._update_request_log_progress = AsyncMock(return_value=None)
        handler._create_request_log_placeholder = AsyncMock(return_value={})

        with patch.object(gh.debug_logger, "log_warning") as mock_warn:
            chunks = []
            async for chunk in handler.handle_generation(
                model="omni-1.2-flash-extend",
                prompt="continue camera zoom",
                images=None,
                stream=False,
                video_media_id="media-ext-mismatch",
            ):
                chunks.append(chunk)

        self.assertEqual(chunks, ['{"ok": true}'])
        self.assertEqual(captured["select_kwargs"].get("preferred_token_id"), 3)
        self.assertEqual(captured["video_token_id"], 9)
        self.assertEqual(captured["video_project_id"], "proj-default-9")
        warning_messages = [call.args[0] for call in mock_warn.call_args_list if call.args]
        self.assertTrue(
            any(
                "media-ext-mismatch" in msg and "3" in msg and "9" in msg
                for msg in warning_messages
            ),
            f"Expected origin mismatch warning, got: {warning_messages}",
        )

    async def test_extend_flow_queries_db_once_for_unknown_media_across_failover(self):
        tokens = [
            SimpleNamespace(
                id=1,
                email="first@example.com",
                is_active=True,
                credits=0,
                user_paygate_tier="PAYGATE_TIER_TWO",
                current_project_id="proj-1",
            ),
            SimpleNamespace(
                id=2,
                email="second@example.com",
                is_active=True,
                credits=25000,
                user_paygate_tier="PAYGATE_TIER_TWO",
                current_project_id="proj-2",
            ),
        ]
        attempts = 0

        async def select_token(**kwargs):
            exclude = kwargs.get("exclude_token_ids") or set()
            for token in tokens:
                if token.id not in exclude:
                    return token
            return None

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
            nonlocal attempts
            attempts += 1
            if token.id == 1:
                raise RuntimeError("PUBLIC_ERROR_USER_QUOTA_REACHED")
            generation_result["success"] = True
            yield '{"ok": true}'

        db_get_spy = AsyncMock(wraps=self.db.get_video_media_origin)
        self.db.get_video_media_origin = db_get_spy

        handler = GenerationHandler(
            flow_client=SimpleNamespace(
                prefill_remote_browser_pool=AsyncMock(return_value=None),
            ),
            token_manager=SimpleNamespace(
                ensure_project_exists=AsyncMock(side_effect=lambda tid: f"proj-{tid}"),
                ensure_valid_token=AsyncMock(side_effect=lambda t: t),
                record_error=AsyncMock(return_value=None),
                record_usage=AsyncMock(return_value=None),
                record_success=AsyncMock(return_value=None),
            ),
            load_balancer=SimpleNamespace(
                select_token=AsyncMock(side_effect=select_token),
                release_pending=AsyncMock(return_value=None),
                mark_quota_cooldown=lambda *args, **kwargs: None,
                update_quota_credit_baseline=lambda *args, **kwargs: None,
                clear_quota_cooldown=lambda *args, **kwargs: None,
            ),
            db=self.db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )
        handler._handle_video_generation = fake_handle_video_generation
        handler._refresh_token_credits = AsyncMock(return_value=0)
        handler._update_request_log_progress = AsyncMock(return_value=None)
        handler._create_request_log_placeholder = AsyncMock(return_value={})

        chunks = []
        async for chunk in handler.handle_generation(
            model="omni-1.2-flash-extend",
            prompt="extend unknown clip",
            images=None,
            stream=False,
            video_media_id="unknown-media-id",
        ):
            chunks.append(chunk)

        self.assertEqual(chunks, ['{"ok": true}'])
        self.assertEqual(attempts, 2)
        self.assertEqual(db_get_spy.await_count, 1)

    async def test_poll_video_result_records_origin_before_upsample_recursion(self):
        orig_media_id = "11111111-1111-1111-1111-111111111111"
        upsampled_media_id = "22222222-2222-2222-2222-222222222222"
        token = SimpleNamespace(
            id=5,
            at="test-at",
            st="test-st",
            user_paygate_tier="PAYGATE_TIER_TWO",
            video_concurrency=1,
            google_cookies=None,
        )

        poll_responses = [
            {
                "operations": [
                    {
                        "status": "MEDIA_GENERATION_STATUS_SUCCESSFUL",
                        "operation": {
                            "name": "op-orig",
                            "metadata": {
                                "video": {
                                    "fifeUrl": f"https://example.com/video/{orig_media_id}?sig=1",
                                    "mediaGenerationId": orig_media_id,
                                    "aspectRatio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                                }
                            },
                        },
                    }
                ]
            },
            {
                "operations": [
                    {
                        "status": "MEDIA_GENERATION_STATUS_SUCCESSFUL",
                        "operation": {
                            "name": "op-upsample",
                            "metadata": {
                                "video": {
                                    "fifeUrl": f"https://example.com/video/{upsampled_media_id}?sig=2",
                                    "mediaGenerationId": upsampled_media_id,
                                    "aspectRatio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                                }
                            },
                        },
                    }
                ]
            },
        ]
        seen_before_upsample = {}

        async def fake_upsample_video(**kwargs):
            # Original media origin must already be persisted before upsample recursion starts
            seen_before_upsample["in_l1"] = gh._VIDEO_MEDIA_ORIGINS.get(orig_media_id)
            seen_before_upsample["in_db"] = await self.db.get_video_media_origin(orig_media_id)
            return {"operations": [{"operation": {"name": "op-upsample"}, "name": "op-upsample"}]}

        flow_client = SimpleNamespace(
            check_video_status=AsyncMock(side_effect=poll_responses),
            upsample_video=AsyncMock(side_effect=fake_upsample_video),
        )
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=SimpleNamespace(),
            load_balancer=SimpleNamespace(),
            db=self.db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=None,
        )
        handler._update_request_log_progress = AsyncMock(return_value=None)

        generation_result = handler._create_generation_result()
        response_state = handler._create_response_state()

        with (
            patch.object(gh.asyncio, "sleep", AsyncMock(return_value=None)),
            patch.object(gh.config, "_config", {**gh.config._config, "cache": {"enabled": False}}),
        ):
            chunks = []
            async for chunk in handler._poll_video_result(
                token=token,
                project_id="proj-upsample-5",
                operations=[{"operation": {"name": "op-orig"}, "name": "op-orig"}],
                stream=False,
                upsample_config={
                    "resolution": "VIDEO_RESOLUTION_1080P",
                    "model_key": "veo_3_1_upsampler_1080p",
                },
                generation_result=generation_result,
                response_state=response_state,
            ):
                chunks.append(chunk)

        self.assertTrue(generation_result["success"])
        self.assertEqual(len(chunks), 1)
        self.assertEqual(seen_before_upsample["in_l1"], (5, "proj-upsample-5"))
        self.assertEqual(seen_before_upsample["in_db"], (5, "proj-upsample-5"))
        self.assertEqual(
            await self.db.get_video_media_origin(orig_media_id),
            (5, "proj-upsample-5"),
        )
        self.assertEqual(
            await self.db.get_video_media_origin(upsampled_media_id),
            (5, "proj-upsample-5"),
        )

    async def test_direct_media_video_generation_records_origin(self):
        direct_uuid = "33333333-3333-3333-3333-333333333333"
        token = SimpleNamespace(
            id=6,
            at="test-at",
            st="test-st",
            user_paygate_tier="PAYGATE_TIER_TWO",
            video_concurrency=1,
            google_cookies=None,
        )
        flow_client = SimpleNamespace(
            generate_video_text=AsyncMock(
                side_effect=[
                    {
                        "direct_media": True,
                        "video_url": f"https://example.com/video/{direct_uuid}?sig=abc",
                        "projectId": "proj-direct-6",
                    },
                    {
                        "direct_media": True,
                        "video_url": "https://example.com/cdn/direct-video.mp4",
                        "mediaGenerationId": "explicit-direct-media-id",
                        "projectId": "proj-direct-6",
                    },
                ]
            ),
            get_request_fingerprint=lambda: {},
        )
        token_manager = SimpleNamespace(
            record_usage=AsyncMock(return_value=None),
            record_success=AsyncMock(return_value=None),
        )
        load_balancer = SimpleNamespace(
            clear_quota_cooldown=lambda *args, **kwargs: None,
        )
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=self.db,
            concurrency_manager=SimpleNamespace(
                acquire_video=AsyncMock(return_value=True),
                release_video=AsyncMock(return_value=None),
            ),
            proxy_manager=None,
        )
        handler._update_request_log_progress = AsyncMock(return_value=None)
        handler._log_request = AsyncMock(return_value=None)

        model_config = {
            "type": "video",
            "video_type": "t2v",
            "model_key": "veo_3_1_t2v_fast_ultra",
            "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
            "supports_images": False,
        }

        for _ in range(2):
            generation_result = handler._create_generation_result()
            response_state = handler._create_response_state()
            chunks = []
            async for chunk in handler._handle_video_generation(
                token=token,
                project_id="proj-direct-6",
                model_config=model_config,
                prompt="direct media test",
                images=None,
                stream=False,
                response_state=response_state,
                generation_result=generation_result,
                request_log_state={},
            ):
                chunks.append(chunk)
            self.assertTrue(generation_result["success"])
            self.assertEqual(len(chunks), 1)

        self.assertEqual(
            await self.db.get_video_media_origin(direct_uuid),
            (6, "proj-direct-6"),
        )
        self.assertEqual(
            await self.db.get_video_media_origin("explicit-direct-media-id"),
            (6, "proj-direct-6"),
        )


if __name__ == "__main__":
    unittest.main()
