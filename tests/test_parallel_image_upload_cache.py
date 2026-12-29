import asyncio
import contextvars
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import PAYGATE_TIER_ONE
from src.core.database import Database
from src.core.models import Project, Token
from src.services import generation_handler as gh
from src.services.flow_frontend import FlowFrontendMixin
from src.services.generation_handler import (
    GenerationHandler,
    _is_stale_uploaded_media_error,
    evict_uploaded_image_cache_for_project,
    evict_uploaded_image_cache_for_token,
)
from src.services.token_manager import TokenManager


def _make_token(token_id: int = 1, project_id: str = "proj-1"):
    return types.SimpleNamespace(
        id=token_id,
        email=f"user{token_id}@example.com",
        at=f"at-token-{token_id}",
        user_paygate_tier=PAYGATE_TIER_ONE,
        image_concurrency=-1,
        video_concurrency=-1,
        current_project_id=project_id,
        google_cookies="OSID=dummy",
    )


def _make_handler(db=None, flow_client=None):
    if flow_client is None:
        flow_client = types.SimpleNamespace(
            upload_image=AsyncMock(return_value="media-default"),
            generate_image=AsyncMock(
                return_value=(
                    {
                        "media": [
                            {
                                "name": "gen-media-1",
                                "image": {
                                    "generatedImage": {
                                        "fifeUrl": "https://flow-content.google/image/out.png"
                                    }
                                },
                            }
                        ]
                    },
                    "SESS-1",
                    {},
                )
            ),
            upsample_image=AsyncMock(
                return_value="https://flow-content.google/image/up.png"
            ),
            generate_video_start_end=AsyncMock(
                return_value={
                    "direct_media": True,
                    "video_url": "https://flow-content.google/video/i2v.mp4",
                    "media_id": "vid-i2v-1",
                }
            ),
            generate_video_start_image=AsyncMock(
                return_value={
                    "direct_media": True,
                    "video_url": "https://flow-content.google/video/i2v1.mp4",
                    "media_id": "vid-i2v-single",
                }
            ),
            generate_video_reference_images=AsyncMock(
                return_value={
                    "direct_media": True,
                    "video_url": "https://flow-content.google/video/r2v.mp4",
                    "media_id": "vid-r2v-1",
                }
            ),
        )
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.db = db
    handler.flow_client = flow_client
    handler.token_manager = types.SimpleNamespace(
        record_usage=AsyncMock(),
        record_success=AsyncMock(),
        record_error=AsyncMock(),
    )
    handler.load_balancer = types.SimpleNamespace(
        release_pending=AsyncMock(),
        clear_quota_cooldown=Mock(),
    )
    handler.file_cache = types.SimpleNamespace(
        download_and_cache=AsyncMock(return_value="cached.png")
    )
    handler._update_request_log_progress = AsyncMock()
    handler._get_base_url = Mock(return_value="http://localhost:8000")
    handler._record_video_media_origin = AsyncMock()
    handler.proxy_manager = None
    return handler


class ParallelImageUploadCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_l1 = dict(gh._UPLOADED_IMAGE_CACHE)
        self._orig_inflight = dict(gh._UPLOADED_IMAGE_INFLIGHT)
        gh._UPLOADED_IMAGE_CACHE.clear()
        gh._UPLOADED_IMAGE_INFLIGHT.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_upload_cache.db")
        self.db = Database(db_path=self.db_path, pool_connections=False)
        await self.db.init_db()

    async def asyncTearDown(self):
        gh._UPLOADED_IMAGE_CACHE.clear()
        gh._UPLOADED_IMAGE_CACHE.update(self._orig_l1)
        gh._UPLOADED_IMAGE_INFLIGHT.clear()
        gh._UPLOADED_IMAGE_INFLIGHT.update(self._orig_inflight)
        self._tmpdir.cleanup()

    async def test_parallel_upload_runs_concurrently_and_preserves_order(self):
        images = [f"image-bytes-{i}".encode("utf-8") for i in range(4)]
        index_by_bytes = {images[i]: i for i in range(4)}
        expected_ids = {images[i]: f"media-id-{i}" for i in range(4)}
        active = 0
        peak_active = 0
        completion_order = []
        release_gates = {images[i]: asyncio.Event() for i in range(4)}

        async def fake_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal active, peak_active
            idx = index_by_bytes[image_bytes]
            active += 1
            peak_active = max(peak_active, active)
            try:
                # Wait until all 4 uploads are simultaneously active, then release
                # in strict reverse index order (3 -> 2 -> 1 -> 0) to prove both
                # peak_active == 4 and index-order preservation without wall-clock sleeps.
                if active == 4:
                    release_gates[images[3]].set()
                await asyncio.wait_for(release_gates[image_bytes].wait(), timeout=2.0)
                completion_order.append(expected_ids[image_bytes])
                if idx > 0:
                    release_gates[images[idx - 1]].set()
                return expected_ids[image_bytes]
            finally:
                active -= 1

        handler = _make_handler(db=None)
        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload)
        token = _make_token(1, "proj-parallel")

        media_ids, hits, misses = await handler._upload_images_parallel(
            token=token,
            project_id="proj-parallel",
            images=images,
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )

        self.assertEqual(peak_active, 4)
        self.assertEqual(
            media_ids, ["media-id-0", "media-id-1", "media-id-2", "media-id-3"]
        )
        self.assertEqual(hits, 0)
        self.assertEqual(misses, 4)
        self.assertEqual(
            completion_order, ["media-id-3", "media-id-2", "media-id-1", "media-id-0"]
        )

        # Verify FLOW2API_UPLOAD_CONCURRENCY deterministically caps active uploads at 2
        gh._UPLOADED_IMAGE_CACHE.clear()
        active = 0
        peak_active = 0
        completion_order.clear()
        started_events = [asyncio.Event() for _ in range(4)]
        capped_release_events = [asyncio.Event() for _ in range(4)]

        async def fake_upload_capped(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal active, peak_active
            idx = index_by_bytes[image_bytes]
            active += 1
            peak_active = max(peak_active, active)
            started_events[idx].set()
            try:
                await asyncio.wait_for(capped_release_events[idx].wait(), timeout=2.0)
                completion_order.append(expected_ids[image_bytes])
                return expected_ids[image_bytes]
            finally:
                active -= 1

        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload_capped)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CONCURRENCY": "2"}):
            upload_task = asyncio.create_task(
                handler._upload_images_parallel(
                    token=token,
                    project_id="proj-parallel",
                    images=images,
                    aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                )
            )
            await asyncio.wait_for(
                asyncio.gather(started_events[0].wait(), started_events[1].wait()),
                timeout=2.0,
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(peak_active, 2)
            self.assertFalse(started_events[2].is_set())
            self.assertFalse(started_events[3].is_set())

            # Complete first wave in reverse order (1 then 0), unlocking wave 2 (2 and 3)
            capped_release_events[1].set()
            capped_release_events[0].set()
            await asyncio.wait_for(
                asyncio.gather(started_events[2].wait(), started_events[3].wait()),
                timeout=2.0,
            )
            self.assertEqual(peak_active, 2)
            capped_release_events[3].set()
            capped_release_events[2].set()
            media_ids_capped, hits_c, misses_c = await asyncio.wait_for(
                upload_task, timeout=2.0
            )
        self.assertEqual(peak_active, 2)
        self.assertEqual(
            media_ids_capped, ["media-id-0", "media-id-1", "media-id-2", "media-id-3"]
        )
        self.assertEqual((hits_c, misses_c), (0, 4))

    async def test_upload_concurrency_and_ttl_env_defaults_and_clamping(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLOW2API_UPLOAD_CONCURRENCY", None)
            os.environ.pop("FLOW2API_UPLOAD_CACHE_TTL_SECONDS", None)
            self.assertEqual(gh._get_upload_concurrency(), 4)
            self.assertEqual(gh._get_upload_cache_ttl_seconds(), 1800)

        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CONCURRENCY": "2"}):
            self.assertEqual(gh._get_upload_concurrency(), 2)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CONCURRENCY": "0"}):
            self.assertEqual(gh._get_upload_concurrency(), 1)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CONCURRENCY": "99"}):
            self.assertEqual(gh._get_upload_concurrency(), 8)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CONCURRENCY": "invalid"}):
            self.assertEqual(gh._get_upload_concurrency(), 4)

        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "0"}):
            self.assertEqual(gh._get_upload_cache_ttl_seconds(), 0)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "-50"}):
            self.assertEqual(gh._get_upload_cache_ttl_seconds(), 0)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "600"}):
            self.assertEqual(gh._get_upload_cache_ttl_seconds(), 600)
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "bad"}):
            self.assertEqual(gh._get_upload_cache_ttl_seconds(), 1800)

    async def test_l1_cache_hit_and_token_project_isolation(self):
        counter = 0

        async def fake_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal counter
            counter += 1
            return f"media-{kwargs.get('token_id')}-{kwargs.get('project_id')}-{counter}"

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload)
        img_a = b"shared-reference-image-a"
        img_b = b"shared-reference-image-b"

        token1 = _make_token(1, "proj-1")
        token2 = _make_token(2, "proj-1")

        # First upload: cold miss
        ids_1, hits_1, misses_1 = await handler._upload_images_parallel(
            token=token1,
            project_id="proj-1",
            images=[img_a, img_b],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((hits_1, misses_1), (0, 2))
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

        # Second upload same (token_id, project_id, image_bytes): L1 hit, zero upstream calls
        ids_2, hits_2, misses_2 = await handler._upload_images_parallel(
            token=token1,
            project_id="proj-1",
            images=[img_a, img_b],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual(ids_2, ids_1)
        self.assertEqual((hits_2, misses_2), (2, 0))
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

        # Different token_id MUST NOT reuse token1's cached media_id
        ids_t2, hits_t2, misses_t2 = await handler._upload_images_parallel(
            token=token2,
            project_id="proj-1",
            images=[img_a],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((hits_t2, misses_t2), (0, 1))
        self.assertNotEqual(ids_t2[0], ids_1[0])
        self.assertEqual(handler.flow_client.upload_image.await_count, 3)

        # Same token_id, different project_id MUST NOT reuse proj-1's cached media_id
        ids_p2, hits_p2, misses_p2 = await handler._upload_images_parallel(
            token=token1,
            project_id="proj-2",
            images=[img_a],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((hits_p2, misses_p2), (0, 1))
        self.assertNotEqual(ids_p2[0], ids_1[0])
        self.assertEqual(handler.flow_client.upload_image.await_count, 4)

    async def test_ttl_expiry_and_ttl_zero_disable(self):
        counter = 0

        async def fake_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal counter
            counter += 1
            return f"fresh-{counter}"

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload)
        token = _make_token(1, "proj-ttl")
        img = b"ttl-test-bytes"

        # TTL = 0 disables L1 and L2 caching completely
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "0"}):
            id1, hit1 = await handler._upload_image_cached(
                token=token,
                project_id="proj-ttl",
                image_bytes=img,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            )
            id2, hit2 = await handler._upload_image_cached(
                token=token,
                project_id="proj-ttl",
                image_bytes=img,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            )
        self.assertEqual((id1, hit1), ("fresh-1", False))
        self.assertEqual((id2, hit2), ("fresh-2", False))
        self.assertEqual(len(gh._UPLOADED_IMAGE_CACHE), 0)

        # L1 + L2 TTL expiry triggers fresh upload
        with patch.dict(os.environ, {"FLOW2API_UPLOAD_CACHE_TTL_SECONDS": "60"}):
            with patch("src.services.generation_handler.time.time", return_value=2000.0), patch(
                "src.core.database.time.time", return_value=2000.0
            ):
                id3, hit3 = await handler._upload_image_cached(
                    token=token,
                    project_id="proj-ttl",
                    image_bytes=img,
                    aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                )
            self.assertEqual((id3, hit3), ("fresh-3", False))

            with patch("src.services.generation_handler.time.time", return_value=2050.0), patch(
                "src.core.database.time.time", return_value=2050.0
            ):
                id4, hit4 = await handler._upload_image_cached(
                    token=token,
                    project_id="proj-ttl",
                    image_bytes=img,
                    aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                )
            self.assertEqual((id4, hit4), ("fresh-3", True))

            with patch("src.services.generation_handler.time.time", return_value=2065.0), patch(
                "src.core.database.time.time", return_value=2065.0
            ):
                id5, hit5 = await handler._upload_image_cached(
                    token=token,
                    project_id="proj-ttl",
                    image_bytes=img,
                    aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                )
            self.assertEqual((id5, hit5), ("fresh-4", False))

    async def test_reassigned_token_does_not_reuse_previous_account_media(self):
        handler = _make_handler(db=self.db)
        upload = handler.flow_client.upload_image
        upload.side_effect = ["first", "second", "third"]
        token = _make_token()
        args = dict(
            token=token, project_id="proj-1", image_bytes=b"same-image",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual(await handler._upload_image_cached(**args), ("first", False))
        token.email = "  USER1@example.com "
        self.assertEqual(await handler._upload_image_cached(**args), ("first", True))
        token.email = "new@example.com"
        self.assertEqual(await handler._upload_image_cached(**args), ("second", False))
        gh._UPLOADED_IMAGE_CACHE.clear()
        token.login_account = "other@example.com"
        self.assertEqual(await handler._upload_image_cached(**args), ("third", False))

    async def test_l2_promotion_preserves_upload_expiry(self):
        handler = _make_handler(db=self.db)
        args = dict(
            token=_make_token(),
            project_id="proj-1",
            image_bytes=b"ref",
            aspect_ratio="wide",
        )
        with (
            patch.dict(os.environ, FLOW2API_UPLOAD_CACHE_TTL_SECONDS="60"),
            patch.object(time, "time") as now,
        ):
            now.return_value = 1000.0
            await handler._upload_image_cached(**args)
            gh._UPLOADED_IMAGE_CACHE.clear()
            now.return_value = 1059.0
            self.assertEqual(
                await handler._upload_image_cached(**args), ("media-default", True)
            )
            now.return_value = 1061.0
            self.assertEqual(
                await handler._upload_image_cached(**args), ("media-default", False)
            )
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

    async def test_l2_sqlite_persistence_across_handlers_pruning_and_upgrade(self):
        img = b"persisted-image-payload"
        token = _make_token(7, "proj-persist")
        sha = gh._upload_image_digest(token, img)

        handler1 = _make_handler(db=self.db)
        handler1.flow_client.upload_image = AsyncMock(return_value="persisted-media-7")
        media_id_1, hit_1 = await handler1._upload_image_cached(
            token=token,
            project_id="proj-persist",
            image_bytes=img,
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((media_id_1, hit_1), ("persisted-media-7", False))
        self.assertEqual(handler1.flow_client.upload_image.await_count, 1)

        # Simulate process restart: clear L1 memory cache and open fresh Database + handler instance
        gh._UPLOADED_IMAGE_CACHE.clear()
        reopened_db = Database(db_path=self.db_path, pool_connections=False)
        await reopened_db.init_db()
        handler2 = _make_handler(db=reopened_db)
        handler2.flow_client.upload_image = AsyncMock(return_value="should-not-be-called")

        media_id_2, hit_2 = await handler2._upload_image_cached(
            token=token,
            project_id="proj-persist",
            image_bytes=img,
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((media_id_2, hit_2), ("persisted-media-7", True))
        handler2.flow_client.upload_image.assert_not_awaited()
        self.assertIn((7, "proj-persist", sha), gh._UPLOADED_IMAGE_CACHE)

        # TTL expiration in L2
        with patch("src.core.database.time.time", return_value=1000.0):
            await self.db.upsert_uploaded_image_cache(9, "proj-ttl", "sha-ttl", "mid-ttl")
        with patch("src.core.database.time.time", return_value=1050.0):
            self.assertEqual(
                await self.db.get_uploaded_image_cache(
                    9, "proj-ttl", "sha-ttl", max_age_seconds=60
                ),
                "mid-ttl",
            )
        with patch("src.core.database.time.time", return_value=1061.0):
            self.assertIsNone(
                await self.db.get_uploaded_image_cache(
                    9, "proj-ttl", "sha-ttl", max_age_seconds=60
                )
            )

        # max_entries pruning in L2 + prune_uploaded_image_cache helper
        prune_db_path = str(Path(self._tmpdir.name) / "prune.db")
        prune_db = Database(db_path=prune_db_path, pool_connections=False)
        await prune_db.init_db()
        with patch(
            "src.core.database.time.time",
            side_effect=[100.0, 101.0, 102.0, 103.0, 104.0],
        ):
            for idx in range(5):
                await prune_db.upsert_uploaded_image_cache(
                    1, "proj-p", f"sha-{idx}", f"media-{idx}", max_entries=3
                )
        with patch("src.core.database.time.time", return_value=105.0):
            self.assertIsNone(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-0")
            )
            self.assertIsNone(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-1")
            )
            self.assertEqual(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-2"),
                "media-2",
            )
            self.assertEqual(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-3"),
                "media-3",
            )
            self.assertEqual(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-4"),
                "media-4",
            )

        # prune_uploaded_image_cache removes stale entries by age
        with patch("src.core.database.time.time", return_value=113.0):
            pruned = await prune_db.prune_uploaded_image_cache(max_age_seconds=10)
            self.assertEqual(pruned, 1)  # sha-2 at 102.0 < 103.0
            self.assertIsNone(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-2")
            )
            self.assertEqual(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-3"),
                "media-3",
            )

        # Delete helper removes targeted hashes only
        deleted = await prune_db.delete_uploaded_image_cache(1, "proj-p", ["sha-3"])
        self.assertEqual(deleted, 1)
        with patch("src.core.database.time.time", return_value=113.0):
            self.assertIsNone(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-3")
            )
            self.assertEqual(
                await prune_db.get_uploaded_image_cache(1, "proj-p", "sha-4"),
                "media-4",
            )

        # Existing DB upgrade compatibility + pooled connection roundtrip
        legacy_db_path = str(Path(self._tmpdir.name) / "legacy.db")
        conn = sqlite3.connect(legacy_db_path)
        try:
            conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        upgraded = Database(db_path=legacy_db_path, pool_connections=True)
        try:
            await upgraded.init_db()
            conn = sqlite3.connect(legacy_db_path)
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
            self.assertIn("uploaded_image_cache", tables)
            self.assertIn("idx_uploaded_image_cache_updated_at", indexes)

            await upgraded.upsert_uploaded_image_cache(
                4, "proj-legacy", "sha-legacy", "media-legacy-1"
            )
            self.assertEqual(
                await upgraded.get_uploaded_image_cache(
                    4, "proj-legacy", "sha-legacy"
                ),
                "media-legacy-1",
            )
        finally:
            await upgraded.close()

    async def test_singleflight_deduplicates_duplicate_images_and_concurrent_requests(self):
        upload_calls = 0

        async def slow_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal upload_calls
            upload_calls += 1
            await asyncio.sleep(0.08)
            return f"sf-media-{upload_calls}"

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(side_effect=slow_upload)
        token = _make_token(3, "proj-sf")
        dup_img = b"identical-image-bytes"

        # Case 1: Two identical images inside the same cold request (in-request dedup != cache hit)
        upload_stats = {}
        media_ids, hits, misses = await handler._upload_images_parallel(
            token=token,
            project_id="proj-sf",
            images=[dup_img, dup_img],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            stats=upload_stats,
        )
        self.assertEqual(upload_calls, 1)
        self.assertEqual(media_ids, ["sf-media-1", "sf-media-1"])
        self.assertEqual((hits, misses), (0, 1))
        self.assertEqual(upload_stats["in_request_dedup_hits"], 1)
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)

        # Case 2: Two concurrent requests for another uncached image
        img_concurrent = b"concurrent-request-image"
        r1, r2 = await asyncio.gather(
            handler._upload_image_cached(
                token=token,
                project_id="proj-sf",
                image_bytes=img_concurrent,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            ),
            handler._upload_image_cached(
                token=token,
                project_id="proj-sf",
                image_bytes=img_concurrent,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            ),
        )
        self.assertEqual(upload_calls, 2)
        self.assertEqual(r1[0], "sf-media-2")
        self.assertEqual(r2[0], "sf-media-2")
        self.assertEqual(sorted([r1[1], r2[1]]), [False, True])
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)

        # Case 3: In-flight error propagates cleanly and cleans up _UPLOADED_IMAGE_INFLIGHT
        img_fail = b"singleflight-fail-image"
        fail_attempts = 0

        async def flaky_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal fail_attempts
            fail_attempts += 1
            await asyncio.sleep(0.05)
            if fail_attempts == 1:
                raise RuntimeError("transient upload error")
            return "recovered-media-id"

        handler.flow_client.upload_image = AsyncMock(side_effect=flaky_upload)
        results = await asyncio.gather(
            handler._upload_image_cached(
                token=token,
                project_id="proj-sf",
                image_bytes=img_fail,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            ),
            handler._upload_image_cached(
                token=token,
                project_id="proj-sf",
                image_bytes=img_fail,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            ),
            return_exceptions=True,
        )
        self.assertEqual(fail_attempts, 1)
        self.assertTrue(all(isinstance(r, RuntimeError) for r in results))
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)

        # Subsequent retry succeeds cleanly
        recovered_id, recovered_hit = await handler._upload_image_cached(
            token=token,
            project_id="proj-sf",
            image_bytes=img_fail,
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((recovered_id, recovered_hit), ("recovered-media-id", False))

    async def test_l1_lru_eviction_and_db_error_resilience(self):
        with patch.object(gh, "_UPLOADED_IMAGE_CACHE_MAX", 2):
            GenerationHandler._cache_uploaded_image_l1((1, "p", "h0"), "m0")
            GenerationHandler._cache_uploaded_image_l1((1, "p", "h1"), "m1")
            gh._UPLOADED_IMAGE_CACHE.move_to_end((1, "p", "h0"))
            GenerationHandler._cache_uploaded_image_l1((1, "p", "h2"), "m2")
            self.assertEqual(
                list(gh._UPLOADED_IMAGE_CACHE.keys()),
                [(1, "p", "h0"), (1, "p", "h2")],
            )

        # DB errors on L2 read/write/delete must never break uploads
        broken_db = types.SimpleNamespace(
            get_uploaded_image_cache=AsyncMock(side_effect=RuntimeError("db read err")),
            upsert_uploaded_image_cache=AsyncMock(
                side_effect=RuntimeError("db write err")
            ),
            delete_uploaded_image_cache=AsyncMock(
                side_effect=RuntimeError("db delete err")
            ),
        )
        handler = _make_handler(db=broken_db)
        handler.flow_client.upload_image = AsyncMock(return_value="ok-despite-db")
        token = _make_token(55, "proj-broken-db")
        mid, hit = await handler._upload_image_cached(
            token=token,
            project_id="proj-broken-db",
            image_bytes=b"resilient-bytes",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual((mid, hit), ("ok-despite-db", False))
        await handler._invalidate_uploaded_images(
            token, "proj-broken-db", [b"resilient-bytes"]
        )

    async def test_stale_cache_invalidation_and_one_shot_retry_in_image_generation(self):
        token = _make_token(11, "proj-stale")
        img1 = b"stale-ref-1"
        img2 = b"stale-ref-2"
        sha1 = gh._upload_image_digest(token, img1)
        sha2 = gh._upload_image_digest(token, img2)

        # Pre-populate L1 + L2 with stale media IDs
        await self.db.upsert_uploaded_image_cache(11, "proj-stale", sha1, "stale-id-1")
        await self.db.upsert_uploaded_image_cache(11, "proj-stale", sha2, "stale-id-2")
        GenerationHandler._cache_uploaded_image_l1(
            (11, "proj-stale", sha1), "stale-id-1"
        )
        GenerationHandler._cache_uploaded_image_l1(
            (11, "proj-stale", sha2), "stale-id-2"
        )

        handler = _make_handler(db=self.db)
        reupload_map = {img1: "fresh-id-1", img2: "fresh-id-2"}
        handler.flow_client.upload_image = AsyncMock(
            side_effect=lambda at, b, ar, **kw: reupload_map[b]
        )

        seen_inputs = []

        async def fake_generate_image(**kwargs):
            seen_inputs.append(list(kwargs["image_inputs"]))
            if len(seen_inputs) == 1:
                raise RuntimeError("Flow frontend RPC rejected: code=[5], error=MEDIA_NOT_FOUND")
            return (
                {
                    "media": [
                        {
                            "name": "gen-retry-ok",
                            "image": {
                                "generatedImage": {
                                    "fifeUrl": "https://flow-content.google/image/ok.png"
                                }
                            },
                        }
                    ]
                },
                "SESS-RETRY",
                {},
            )

        handler.flow_client.generate_image = AsyncMock(side_effect=fake_generate_image)

        model_config = {
            "type": "image",
            "model_name": "BELUGA",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        }
        perf_trace = {}
        chunks = [
            chunk
            async for chunk in handler._handle_image_generation(
                token=token,
                project_id="proj-stale",
                model_config=model_config,
                prompt="make it bright",
                images=[img1, img2],
                stream=False,
                perf_trace=perf_trace,
                segment_edits=[{"segments": [{"box": [0, 0, 10, 10]}]}],
            )
        ]

        self.assertEqual(len(chunks), 1)
        self.assertIn("https://flow-content.google/image/ok.png", chunks[0])
        self.assertEqual(handler.flow_client.generate_image.await_count, 2)
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

        # First call used cached stale IDs; retry used fresh IDs with exact SOURCE/REFERENCE types
        self.assertEqual(
            seen_inputs[0],
            [
                {"name": "stale-id-1", "imageInputType": "IMAGE_INPUT_TYPE_SOURCE"},
                {"name": "stale-id-2", "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"},
            ],
        )
        self.assertEqual(
            seen_inputs[1],
            [
                {"name": "fresh-id-1", "imageInputType": "IMAGE_INPUT_TYPE_SOURCE"},
                {"name": "fresh-id-2", "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"},
            ],
        )

        # L1 and L2 should now contain the fresh media IDs
        self.assertEqual(
            gh._UPLOADED_IMAGE_CACHE[(11, "proj-stale", sha1)][0], "fresh-id-1"
        )
        self.assertEqual(
            await self.db.get_uploaded_image_cache(11, "proj-stale", sha1),
            "fresh-id-1",
        )
        self.assertEqual(
            await self.db.get_uploaded_image_cache(11, "proj-stale", sha2),
            "fresh-id-2",
        )
        self.assertEqual(perf_trace["image_generation"]["upload_cache_stale_retries"], 1)

    async def test_stale_cache_retries_at_most_once_when_fresh_upload_still_fails(self):
        token = _make_token(12, "proj-stale-once")
        img = b"stale-ref-single"
        sha = gh._upload_image_digest(token, img)
        GenerationHandler._cache_uploaded_image_l1(
            (12, "proj-stale-once", sha), "stale-id"
        )

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(return_value="fresh-id")
        handler.flow_client.generate_image = AsyncMock(
            side_effect=RuntimeError("Flow frontend RPC rejected: code=[5], error=MEDIA_NOT_FOUND")
        )

        with self.assertRaises(RuntimeError):
            _ = [
                c
                async for c in handler._handle_image_generation(
                    token=token,
                    project_id="proj-stale-once",
                    model_config={
                        "type": "image",
                        "model_name": "BELUGA",
                        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
                    },
                    prompt="still not found",
                    images=[img],
                    stream=False,
                )
            ]

        # Must only retry once (2 total generate_image calls, 1 fresh re-upload)
        self.assertEqual(handler.flow_client.generate_image.await_count, 2)
        self.assertEqual(handler.flow_client.upload_image.await_count, 1)

    async def test_non_stale_errors_do_not_trigger_stale_cache_retry(self):
        for message in (
            "NOT_FOUND",
            "Flow RPC rejected: code=[5]",
            "Flow RPC rejected: code=[5, 7]",
            "INVALID_ARGUMENT: image dimensions",
            "INVALID_ARGUMENT: reference count",
        ):
            with self.subTest(message=message):
                self.assertFalse(_is_stale_uploaded_media_error(RuntimeError(message)))
        self.assertTrue(
            _is_stale_uploaded_media_error(RuntimeError("Media not found in project"))
        )
        self.assertTrue(
            _is_stale_uploaded_media_error(
                RuntimeError("INVALID_ARGUMENT: reference media id is invalid")
            )
        )
        # gRPC NOT_FOUND is code=[5], NOT HTTP 5xx codes like code=[500]/502/503/504
        for http_5xx in ("code=[500]", "code=[502]", "code=[503]", "code=[504]"):
            with self.subTest(http_5xx=http_5xx):
                self.assertFalse(
                    _is_stale_uploaded_media_error(
                        RuntimeError(f"Flow frontend RPC rejected: {http_5xx}")
                    )
                )
        # Word-boundary HTTP 401/403/429 exclusion must not match digits inside IDs/timestamps
        self.assertTrue(
            _is_stale_uploaded_media_error(
                RuntimeError("NOT_FOUND: media 550e8400401e29b missing ts=1714290000")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("HTTP 403 Forbidden: NOT_FOUND")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("HTTP 429 Too Many Requests: code=[5]")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("INVALID_ARGUMENT: prompt length exceeded")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("HTTP 401 Unauthorized NOT_FOUND")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("Flow cookie 楠岃瘉澶辫触: HTTP 401")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("PUBLIC_ERROR_USER_QUOTA_REACHED")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("Failed to obtain reCAPTCHA token")
            )
        )
        self.assertFalse(
            _is_stale_uploaded_media_error(
                RuntimeError("DEPRECATED_MODEL_KEY: code=[5]")
            )
        )

        uncertain_err = RuntimeError("Media not found")
        uncertain_err.outcome_unknown = True
        self.assertFalse(_is_stale_uploaded_media_error(uncertain_err))

        sub_uncertain = RuntimeError("Media not found")
        sub_uncertain.submission_uncertain = True
        self.assertFalse(_is_stale_uploaded_media_error(sub_uncertain))

        errors = (
            ("plain", RuntimeError("Project not found")),
            ("auth_401", RuntimeError("Flow cookie 楠岃瘉澶辫触: HTTP 401")),
            ("outcome_unknown", uncertain_err),
            ("submission_uncertain", sub_uncertain),
            ("project", RuntimeError("NOT_FOUND: project missing")),
            ("model", RuntimeError("MODEL_NOT_FOUND")),
            ("generic", RuntimeError("Flow RPC rejected: code=[5]")),
            ("policy", RuntimeError("PUBLIC_ERROR_UNSAFE_GENERATION: Media not found")),
            ("permission", RuntimeError("PERMISSION_DENIED: Media not found")),
        )
        for (label, err), native in product(errors, (False, True)):
            with self.subTest(case=label, native=native):
                gh._UPLOADED_IMAGE_CACHE.clear()
                token = _make_token(21, f"proj-{label}")
                img = f"cached-img-{label}".encode("utf-8")
                sha = gh._upload_image_digest(token, img)
                GenerationHandler._cache_uploaded_image_l1(
                    (21, f"proj-{label}", sha), "cached-mid"
                )
                handler = _make_handler(db=self.db)
                handler.flow_client.upload_image = AsyncMock(
                    return_value="should-not-reupload"
                )
                handler.flow_client.generate_image = AsyncMock(side_effect=err)

                with self.assertRaises(RuntimeError):
                    _ = [
                        c
                        async for c in handler._handle_image_generation(
                            token=token,
                            project_id=f"proj-{label}",
                            model_config={
                                "type": "image",
                                "model_name": "BELUGA",
                                "native_2k": native,
                                "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
                                "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
                            },
                            prompt="test",
                            images=[img],
                            stream=False,
                        )
                    ]
                self.assertEqual(handler.flow_client.generate_image.await_count, 1)
                handler.flow_client.upload_image.assert_not_awaited()
                self.assertIn((21, f"proj-{label}", sha), gh._UPLOADED_IMAGE_CACHE)

    async def test_video_generic_not_found_does_not_resubmit(self):
        handler = _make_handler(db=self.db)
        image = b"video-reference"
        key = (1, "proj-1", gh._upload_image_digest(_make_token(), image))
        GenerationHandler._cache_uploaded_image_l1(key, "cached-id")
        submit = handler.flow_client.generate_video_start_image
        submit.side_effect = RuntimeError("Flow frontend RPC rejected: code=[5]")
        with self.assertRaises(RuntimeError):
            _ = [
                chunk
                async for chunk in handler._handle_video_generation(
                    token=_make_token(),
                    project_id="proj-1",
                    model_config={
                        "type": "video",
                        "video_type": "i2v",
                        "model_key": "veo_3_1_i2v_s_fast_fl_ultra",
                        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                        "min_images": 1,
                        "max_images": 2,
                    },
                    prompt="animate",
                    images=[image],
                    stream=False,
                    request_log_state={},
                )
            ]
        submit.assert_awaited_once()
        handler.flow_client.upload_image.assert_not_awaited()
        self.assertIn(key, gh._UPLOADED_IMAGE_CACHE)

    async def test_missing_source_video_does_not_invalidate_reference_image(self):
        handler = _make_handler(db=self.db)
        token = _make_token()
        image = b"edit-reference"
        key = (token.id, "proj-1", gh._upload_image_digest(token, image))
        GenerationHandler._cache_uploaded_image_l1(key, "cached-id")
        handler.flow_client.upload_video = AsyncMock(
            return_value={"mediaId": "source", "durationSeconds": 5.0}
        )
        submit = AsyncMock(side_effect=RuntimeError("Source video media not found"))
        handler.flow_client.generate_video_edit = submit
        with self.assertRaisesRegex(RuntimeError, "Source video media not found"):
            async for _ in handler._handle_video_generation(
                token=token,
                project_id="proj-1",
                model_config={
                    "type": "video", "video_type": "omni",
                    "model_key": "macaron_cookie_t2v_8s",
                    "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                    "min_images": 0, "max_images": 3,
                },
                prompt="edit", images=[image], source_videos=[b"clip"],
                stream=False, request_log_state={},
            ):
                pass
        submit.assert_awaited_once()
        handler.flow_client.upload_image.assert_not_awaited()
        self.assertIn(key, gh._UPLOADED_IMAGE_CACHE)

    async def test_multi_image_video_uploads_parallel_order_and_cache(self):
        token = _make_token(41, "proj-vid")
        frame_start = b"video-frame-start"
        frame_end = b"video-frame-end"
        ref_a = b"video-ref-a"
        ref_b = b"video-ref-b"
        ref_c = b"video-ref-c"

        delays = {
            frame_start: 0.12,
            frame_end: 0.04,
            ref_a: 0.12,
            ref_b: 0.08,
            ref_c: 0.04,
        }
        id_map = {
            frame_start: "vid-start-id",
            frame_end: "vid-end-id",
            ref_a: "vid-ref-a-id",
            ref_b: "vid-ref-b-id",
            ref_c: "vid-ref-c-id",
        }

        async def fake_upload(at, image_bytes, aspect_ratio, **kwargs):
            await asyncio.sleep(delays[image_bytes])
            return id_map[image_bytes]

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload)

        # I2V 2-frame: deterministic parallel upload + exact start/end order
        active = 0
        peak_active = 0
        i2v_release = {frame_start: asyncio.Event(), frame_end: asyncio.Event()}

        async def tracked_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            try:
                if image_bytes in i2v_release:
                    if active == 2:
                        i2v_release[frame_end].set()
                    await asyncio.wait_for(i2v_release[image_bytes].wait(), timeout=2.0)
                    if image_bytes == frame_end:
                        i2v_release[frame_start].set()
                return id_map[image_bytes]
            finally:
                active -= 1

        handler.flow_client.upload_image = AsyncMock(side_effect=tracked_upload)
        chunks_i2v = [
            c
            async for c in handler._handle_video_generation(
                token=token,
                project_id="proj-vid",
                model_config={
                    "type": "video",
                    "video_type": "i2v",
                    "model_key": "veo_3_1_i2v_s_fast_fl_ultra",
                    "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                    "min_images": 1,
                    "max_images": 2,
                },
                prompt="animate smoothly",
                images=[frame_start, frame_end],
                stream=False,
                request_log_state={},
            )
        ]
        self.assertEqual(len(chunks_i2v), 1)
        self.assertEqual(peak_active, 2)
        call_kwargs = handler.flow_client.generate_video_start_end.call_args.kwargs
        self.assertEqual(call_kwargs["start_media_id"], "vid-start-id")
        self.assertEqual(call_kwargs["end_media_id"], "vid-end-id")
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

        # Repeat I2V 2-frame: hits cache (zero additional uploads)
        _ = [
            c
            async for c in handler._handle_video_generation(
                token=token,
                project_id="proj-vid",
                model_config={
                    "type": "video",
                    "video_type": "i2v",
                    "model_key": "veo_3_1_i2v_s_fast_fl_ultra",
                    "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                    "min_images": 1,
                    "max_images": 2,
                },
                prompt="animate again",
                images=[frame_start, frame_end],
                stream=False,
                request_log_state={},
            )
        ]
        self.assertEqual(handler.flow_client.upload_image.await_count, 2)

        # R2V 3-ref: parallel upload + exact reference order
        _ = [
            c
            async for c in handler._handle_video_generation(
                token=token,
                project_id="proj-vid",
                model_config={
                    "type": "video",
                    "video_type": "r2v",
                    "model_key": "veo_3_1_r2v_fast",
                    "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                    "min_images": 0,
                    "max_images": 3,
                },
                prompt="combine refs",
                images=[ref_a, ref_b, ref_c],
                stream=False,
                request_log_state={},
            )
        ]
        r2v_kwargs = handler.flow_client.generate_video_reference_images.call_args.kwargs
        self.assertEqual(
            [item["mediaId"] for item in r2v_kwargs["reference_images"]],
            ["vid-ref-a-id", "vid-ref-b-id", "vid-ref-c-id"],
        )
        self.assertEqual(handler.flow_client.upload_image.await_count, 5)

        # Omni R2V with same 3 refs: hits cache completely
        _ = [
            c
            async for c in handler._handle_video_generation(
                token=token,
                project_id="proj-vid",
                model_config={
                    "type": "video",
                    "video_type": "omni",
                    "model_key": "macaron_cookie_t2v_8s",
                    "reference_model_key": "macaron_cookie_r2v_8s",
                    "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
                    "min_images": 0,
                    "max_images": 3,
                },
                prompt="omni combine refs",
                images=[ref_a, ref_b, ref_c],
                stream=False,
                request_log_state={},
            )
        ]
        self.assertEqual(handler.flow_client.upload_image.await_count, 5)

    async def test_singleflight_owner_cancellation_does_not_poison_waiter_or_leak_inflight(
        self,
    ):
        token = _make_token(61, "proj-cancel")
        img = b"singleflight-cancel-img"
        owner_started = asyncio.Event()
        upload_calls = 0

        async def controlled_upload(at, image_bytes, aspect_ratio, **kwargs):
            nonlocal upload_calls
            upload_calls += 1
            if upload_calls == 1:
                owner_started.set()
                await asyncio.Future()  # wait until owner task is cancelled
            return f"recovered-media-{upload_calls}"

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(side_effect=controlled_upload)

        task_a = asyncio.create_task(
            handler._upload_image_cached(
                token=token,
                project_id="proj-cancel",
                image_bytes=img,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            )
        )
        await asyncio.wait_for(owner_started.wait(), timeout=2.0)

        # Request B attaches to Request A's inflight future
        task_b = asyncio.create_task(
            handler._upload_image_cached(
                token=token,
                project_id="proj-cancel",
                image_bytes=img,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 1)

        # Cancel owner Request A; waiter Request B must transparently retry and succeed
        task_a.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task_a

        media_id_b, hit_b = await asyncio.wait_for(task_b, timeout=2.0)
        self.assertEqual(media_id_b, "recovered-media-2")
        self.assertFalse(hit_b)
        self.assertEqual(upload_calls, 2)
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)

        # Also verify cancellation during finally cookie persistence never leaks _UPLOADED_IMAGE_INFLIGHT
        img_cookie = b"singleflight-cookie-cancel-img"
        persist_started = asyncio.Event()

        class _CookieRotatingFlowClient(FlowFrontendMixin):
            async def upload_image(self, at, image_bytes, aspect_ratio, **kwargs):
                orig = kwargs.get("google_cookies")
                if not hasattr(self, "_flow_cookie_storage_ctx"):
                    self._flow_cookie_storage_ctx = contextvars.ContextVar(
                        "flow_cookie_storage", default=None
                    )
                self._flow_cookie_storage_ctx.set((orig, "OSID=rotated-cookie"))
                return "media-before-persist-cancel"

        async def blocking_persist(*args, **kwargs):
            persist_started.set()
            await asyncio.Future()

        handler2 = _make_handler(db=self.db, flow_client=_CookieRotatingFlowClient())
        handler2.token_manager.persist_rotated_cookies = AsyncMock(
            side_effect=blocking_persist
        )

        task_c = asyncio.create_task(
            handler2._upload_image_cached(
                token=token,
                project_id="proj-cancel",
                image_bytes=img_cookie,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            )
        )
        await asyncio.wait_for(persist_started.wait(), timeout=2.0)
        # Inflight key must already be popped BEFORE awaiting persist_rotated_cookies
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)
        task_c.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task_c
        self.assertEqual(len(gh._UPLOADED_IMAGE_INFLIGHT), 0)

    async def test_parallel_upload_cookie_rotation_serializes_cas_and_preserves_parent_context(
        self,
    ):
        def snapshot(a, b, include_old=True):
            pairs = [("__Secure-1PSID", a), ("OSID", b)]
            if include_old:
                pairs.append(("OLD", "removed"))
            return json.dumps(
                [
                    dict(name=k, value=v, domain=".google.com", path="/", secure=True)
                    for k, v in pairs
                ]
            )

        cookies_orig = snapshot("orig", "orig")
        cookies_c1 = snapshot("rot-1", "orig", include_old=False)
        cookies_c2 = snapshot("orig", "rot-2")
        # A conflicting late change must not override a scope already rotated.
        conflict = gh._merge_upload_cookie_changes(
            cookies_orig, snapshot("late", "rot-2"), cookies_c1
        )
        self.assertEqual([item["value"] for item in json.loads(conflict)], ["rot-1", "rot-2"])

        token_model = Token(
            id=None,
            st="frontend-initial",
            email="cookie-race@example.com",
            google_cookies=cookies_orig,
            current_project_id="proj-cookie",
            at="at-cookie",
        )
        token_id = await self.db.add_token(token_model)
        token = await self.db.get_token(token_id)

        img1 = b"cookie-race-img-1"
        img2 = b"cookie-race-img-2"
        both_started = asyncio.Event()
        allow_img2_finish = asyncio.Event()
        started_count = 0

        class _RotatingFlowClient(FlowFrontendMixin):
            def __init__(self):
                self._flow_cookie_storage_ctx = contextvars.ContextVar(
                    "flow_cookie_storage", default=None
                )

            async def upload_image(self, at, image_bytes, aspect_ratio, **kwargs):
                nonlocal started_count
                orig = kwargs.get("google_cookies")
                started_count += 1
                if started_count == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=2.0)
                if image_bytes == img1:
                    self._flow_cookie_storage_ctx.set((orig, cookies_c1))
                    return "mid-c1"
                await asyncio.wait_for(allow_img2_finish.wait(), timeout=2.0)
                self._flow_cookie_storage_ctx.set((orig, cookies_c2))
                return "mid-c2"

        flow_client = _RotatingFlowClient()
        tm = TokenManager(self.db, flow_client)
        orig_persist = tm.persist_rotated_cookies
        persist_order = []

        async def tracked_persist(tok, original_cookies=None):
            res = await orig_persist(tok, original_cookies=original_cookies)
            persist_order.append((original_cookies, res))
            if len(persist_order) == 1:
                allow_img2_finish.set()
            return res

        tm.persist_rotated_cookies = tracked_persist
        handler = _make_handler(db=self.db, flow_client=flow_client)
        handler.token_manager = tm

        media_ids, hits, misses = await handler._upload_images_parallel(
            token=token,
            project_id="proj-cookie",
            images=[img1, img2],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )

        self.assertEqual(media_ids, ["mid-c1", "mid-c2"])
        self.assertEqual((hits, misses), (0, 2))
        self.assertEqual(
            [base for base, _ in persist_order], [cookies_orig, cookies_c1]
        )
        self.assertEqual(
            [(c["name"], c["value"]) for c in json.loads(token.google_cookies)],
            [("__Secure-1PSID", "rot-1"), ("OSID", "rot-2")],
        )
        db_token = await self.db.get_token(token_id)
        self.assertEqual(db_token.google_cookies, token.google_cookies)
        # Parent context must NOT be clobbered with mismatched (orig, c2)
        self.assertIsNone(flow_client._flow_cookie_storage_ctx.get())

        # An independent database write must win even if the in-memory token is stale.
        external = snapshot("external", "external")
        await self.db.update_token(token_id, google_cookies=external)
        flow_client._flow_cookie_storage_ctx.set(
            (cookies_c1, snapshot("late", "orig", False))
        )
        await handler._persist_rotated_upload_cookies(
            token=token,
            original_cookies=cookies_c1,
            batch_snapshots={token.google_cookies},
        )
        self.assertEqual(len(persist_order), 3)
        self.assertIsNone(persist_order[-1][1])
        self.assertEqual((await self.db.get_token(token_id)).google_cookies, external)

        # A change on the in-memory token outside this batch must not be rebased.
        gh._UPLOADED_IMAGE_CACHE.clear()
        token_b = _make_token(62, "proj-cookie-b")
        token_b.google_cookies = cookies_orig
        flow_client_b = _RotatingFlowClient()
        flow_client_b._flow_cookie_storage_ctx.set(("keep-base", "keep-val"))

        async def advance_then_fail_upload(at, image_bytes, aspect_ratio, **kwargs):
            orig = kwargs.get("google_cookies")
            token_b.google_cookies = cookies_c1  # simulated advance
            flow_client_b._flow_cookie_storage_ctx.set((orig, cookies_c2))
            return "mid-b"

        flow_client_b.upload_image = AsyncMock(side_effect=advance_then_fail_upload)
        handler_b = _make_handler(db=self.db, flow_client=flow_client_b)
        handler_b.token_manager.persist_rotated_cookies = AsyncMock(return_value=None)

        await handler_b._upload_images_parallel(
            token=token_b,
            project_id="proj-cookie-b",
            images=[b"img-b"],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertEqual(
            flow_client_b._flow_cookie_storage_ctx.get(), ("keep-base", "keep-val")
        )

        handler_b.token_manager.persist_rotated_cookies.assert_not_awaited()

    async def test_rejected_cookie_write_does_not_update_parent_context(self):
        token = _make_token()
        client = FlowFrontendMixin()
        context = contextvars.ContextVar("flow_cookie_storage", default=None)
        client._flow_cookie_storage_ctx = context

        async def upload(*args, **kwargs):
            context.set((kwargs["google_cookies"], "OSID=stale"))
            return "asset"

        client.upload_image = upload
        handler = _make_handler(db=self.db, flow_client=client)
        handler.token_manager.persist_rotated_cookies = AsyncMock(return_value=None)
        await handler._upload_images_parallel(
            token=token,
            project_id="proj-1",
            images=[b"new"],
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
        )
        self.assertIsNone(context.get())
        handler.token_manager.persist_rotated_cookies.assert_awaited_once()

    async def test_cookie_persist_type_error_does_not_retry(self):
        handler = _make_handler(db=self.db)
        handler.flow_client.get_updated_flow_cookies = Mock(return_value="OSID=updated")
        persist = AsyncMock(side_effect=TypeError("persist failed"))
        handler.token_manager.persist_rotated_cookies = persist
        token = _make_token()
        await handler._persist_rotated_upload_cookies(
            token=token, original_cookies=token.google_cookies
        )
        persist.assert_awaited_once_with(token, original_cookies=token.google_cookies)

    async def test_cold_in_request_duplicate_images_do_not_trigger_stale_cache_retry(
        self,
    ):
        token = _make_token(71, "proj-dup-cold")
        img_a = b"brand-new-duplicate-image"

        handler = _make_handler(db=self.db)
        handler.flow_client.upload_image = AsyncMock(return_value="fresh-dup-media-id")
        handler.flow_client.generate_image = AsyncMock(
            side_effect=RuntimeError("Flow frontend RPC rejected: code=[5], error=MEDIA_NOT_FOUND")
        )

        perf_trace = {}
        with self.assertRaises(RuntimeError):
            _ = [
                c
                async for c in handler._handle_image_generation(
                    token=token,
                    project_id="proj-dup-cold",
                    model_config={
                        "type": "image",
                        "model_name": "BELUGA",
                        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
                    },
                    prompt="cold duplicate images",
                    images=[img_a, img_a],
                    stream=False,
                    perf_trace=perf_trace,
                )
            ]

        # Only 1 upstream upload (in-request deduped), 0 cross-request cache hits,
        # so generation must NOT trigger a spurious stale-cache invalidation + retry!
        self.assertEqual(handler.flow_client.upload_image.await_count, 1)
        self.assertEqual(handler.flow_client.generate_image.await_count, 1)
        self.assertEqual(perf_trace["image_generation"]["upload_cache_hits"], 0)
        self.assertEqual(perf_trace["image_generation"]["upload_cache_misses"], 1)
        self.assertEqual(
            perf_trace["image_generation"]["upload_in_request_dedup_hits"], 1
        )
        self.assertNotIn("upload_cache_stale_retries", perf_trace["image_generation"])

    async def test_l1_and_l2_eviction_on_token_and_project_deletion(self):
        tok1_id = await self.db.add_token(
            Token(
                id=None,
                st="st-evict-1",
                email="evict1@example.com",
                current_project_id="proj-evict-a",
                at="at-1",
            )
        )
        tok2_id = await self.db.add_token(
            Token(
                id=None,
                st="st-evict-2",
                email="evict2@example.com",
                current_project_id="proj-evict-c",
                at="at-2",
            )
        )
        await self.db.add_project(
            Project(project_id="proj-evict-a", token_id=tok1_id, project_name="A")
        )
        await self.db.add_project(
            Project(project_id="proj-evict-b", token_id=tok1_id, project_name="B")
        )
        await self.db.add_project(
            Project(project_id="proj-evict-c", token_id=tok2_id, project_name="C")
        )

        # Populate L1 + L2 across two tokens and three projects
        entries = [
            (tok1_id, "proj-evict-a", "sha-a", "mid-a"),
            (tok1_id, "proj-evict-b", "sha-b", "mid-b"),
            (tok2_id, "proj-evict-c", "sha-c", "mid-c"),
        ]
        for tid, pid, sha, mid in entries:
            GenerationHandler._cache_uploaded_image_l1((tid, pid, sha), mid)
            await self.db.upsert_uploaded_image_cache(tid, pid, sha, mid)

        # Deleting project A evicts only project A from both L1 and L2
        await self.db.delete_project("proj-evict-a")
        self.assertNotIn((tok1_id, "proj-evict-a", "sha-a"), gh._UPLOADED_IMAGE_CACHE)
        self.assertIn((tok1_id, "proj-evict-b", "sha-b"), gh._UPLOADED_IMAGE_CACHE)
        self.assertIn((tok2_id, "proj-evict-c", "sha-c"), gh._UPLOADED_IMAGE_CACHE)
        self.assertIsNone(
            await self.db.get_uploaded_image_cache(tok1_id, "proj-evict-a", "sha-a")
        )
        self.assertEqual(
            await self.db.get_uploaded_image_cache(tok1_id, "proj-evict-b", "sha-b"),
            "mid-b",
        )

        # Deleting token 1 evicts all remaining token 1 entries from both L1 and L2
        await self.db.delete_token(tok1_id)
        self.assertNotIn((tok1_id, "proj-evict-b", "sha-b"), gh._UPLOADED_IMAGE_CACHE)
        self.assertIn((tok2_id, "proj-evict-c", "sha-c"), gh._UPLOADED_IMAGE_CACHE)
        self.assertIsNone(
            await self.db.get_uploaded_image_cache(tok1_id, "proj-evict-b", "sha-b")
        )
        self.assertEqual(
            await self.db.get_uploaded_image_cache(tok2_id, "proj-evict-c", "sha-c"),
            "mid-c",
        )

        # Direct helper smoke checks
        self.assertEqual(evict_uploaded_image_cache_for_project("proj-evict-c"), 1)
        self.assertEqual(len(gh._UPLOADED_IMAGE_CACHE), 0)
        GenerationHandler._cache_uploaded_image_l1(
            (tok2_id, "proj-evict-c", "sha-c2"), "mid-c2"
        )
        self.assertEqual(evict_uploaded_image_cache_for_token(tok2_id), 1)
        self.assertEqual(len(gh._UPLOADED_IMAGE_CACHE), 0)


if __name__ == "__main__":
    unittest.main()
