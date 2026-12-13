import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routes
from src.core.auth import verify_api_key_flexible
from src.services.flow_client import FlowClient
from src.services.idempotency_store import IdempotencyStore
from src.services.token_manager import TokenManager
from src.services.upload_media_cache import UploadMediaCache

JPEG_A = b"\xff\xd8\xff" + b"A" * 32
JPEG_B = b"\xff\xd8\xff" + b"B" * 32
PROJ_1 = "01234567-89ab-cdef-0123-456789abcdef"
PROJ_2 = "fedcba98-7654-3210-fedc-ba9876543210"
MEDIA_1 = "11234567-89ab-cdef-0123-456789abcdef"
MEDIA_2 = "22234567-89ab-cdef-0123-456789abcdef"


class UploadMediaCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_cross_project_account_reuse_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "flow_test.db")
            db = SimpleNamespace(db_path=db_file)
            client = FlowClient(proxy_manager=None, db=db)
            client._get_recaptcha_token = AsyncMock(return_value=("captcha-token", None))
            client._call_flow_frontend_rpc = AsyncMock(
                return_value=[
                    [
                        MEDIA_1,
                        PROJ_1,
                        f"https://flow-content.google/image/{MEDIA_1}?Signature=1",
                    ]
                ]
            )

            # First upload on PROJ_1 hits RPC
            first = await client.upload_image(
                at="cookie-at",
                image_bytes=JPEG_A,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                project_id=PROJ_1,
                token_id=7,
                google_cookies="SID=1",
            )
            self.assertEqual(first, MEDIA_1)
            self.assertEqual(client._call_flow_frontend_rpc.await_count, 1)

            # Second upload of same image on PROJ_2 under SAME token_id=7 reuses MEDIA_1
            # even when passed VIDEO_ASPECT_RATIO_LANDSCAPE
            second = await client.upload_image(
                at="cookie-at",
                image_bytes=JPEG_A,
                aspect_ratio="VIDEO_ASPECT_RATIO_LANDSCAPE",
                project_id=PROJ_2,
                token_id=7,
                google_cookies="SID=1",
            )
            self.assertEqual(second, MEDIA_1)
            self.assertEqual(client._call_flow_frontend_rpc.await_count, 1)

            # Fresh cache instance pointing at the same SQLite DB hits persisted record
            reloaded_cache = UploadMediaCache(db_file)
            key = reloaded_cache.key(7, PROJ_2, JPEG_A, "IMAGE_ASPECT_RATIO_LANDSCAPE")
            self.assertEqual(reloaded_cache.get(key), MEDIA_1)

            # Different token_id=8 MUST NOT reuse token_id=7's private media_id
            client._call_flow_frontend_rpc = AsyncMock(
                return_value=[
                    [
                        MEDIA_2,
                        PROJ_1,
                        f"https://flow-content.google/image/{MEDIA_2}?Signature=1",
                    ]
                ]
            )
            other_acct = await client.upload_image(
                at="cookie-at-2",
                image_bytes=JPEG_A,
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                project_id=PROJ_1,
                token_id=8,
                google_cookies="SID=2",
            )
            self.assertEqual(other_acct, MEDIA_2)
            self.assertEqual(client._call_flow_frontend_rpc.await_count, 1)

    async def test_singleflight_coalesces_concurrent_uploads(self):
        client = FlowClient(proxy_manager=None, db=None)
        client._get_recaptcha_token = AsyncMock(return_value=("captcha-token", None))

        async def _slow_rpc(**kwargs):
            await asyncio.sleep(0.05)
            return [[MEDIA_1, PROJ_1, f"https://flow-content.google/image/{MEDIA_1}?Signature=1"]]

        client._call_flow_frontend_rpc = AsyncMock(side_effect=_slow_rpc)

        results = await asyncio.gather(
            *[
                client.upload_image(
                    at="cookie-at",
                    image_bytes=JPEG_A,
                    aspect_ratio="IMAGE_ASPECT_RATIO_PORTRAIT",
                    project_id=PROJ_1,
                    token_id=42,
                    google_cookies="SID=42",
                )
                for _ in range(5)
            ]
        )
        self.assertEqual(results, [MEDIA_1] * 5)
        self.assertEqual(client._call_flow_frontend_rpc.await_count, 1)

    async def test_token_manager_prefers_project_with_cached_references(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "affinity.db")
            cache = UploadMediaCache(db_file)
            cache.put(cache.key(99, PROJ_2, JPEG_A, "IMAGE_ASPECT_RATIO_LANDSCAPE"), MEDIA_1)
            cache.put(cache.key(99, PROJ_2, JPEG_B, "IMAGE_ASPECT_RATIO_LANDSCAPE"), MEDIA_2)

            p1 = SimpleNamespace(project_id=PROJ_1, project_name="P1", is_active=True, id=1, created_at=None)
            p2 = SimpleNamespace(project_id=PROJ_2, project_name="P2", is_active=True, id=2, created_at=None)
            token_obj = SimpleNamespace(id=99, current_project_id=PROJ_1, current_project_name="P1")

            fake_db = SimpleNamespace(
                db_path=db_file,
                get_token=AsyncMock(return_value=token_obj),
                get_projects_by_token=AsyncMock(return_value=[p1, p2]),
                update_token=AsyncMock(),
            )
            tm = TokenManager(fake_db, flow_client=SimpleNamespace())
            tm._get_project_pool_size = lambda: 2

            chosen = await tm.ensure_project_exists(99, reference_images=[JPEG_A, JPEG_B])
            self.assertEqual(chosen, PROJ_2)


class RequestIdempotencyRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "idem.db")
        self.fake_handler = SimpleNamespace(
            db=SimpleNamespace(db_path=self.db_path),
            flow_client=SimpleNamespace(),
            token_manager=SimpleNamespace(),
            load_balancer=SimpleNamespace(),
        )
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "test-key"
        self.client = TestClient(app)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_chat_completion_idempotency_replay_conflict_and_lookup(self):
        calls = {"count": 0}

        async def _fake_collect(*args, **kwargs):
            calls["count"] += 1
            return '{"id":"chatcmpl-1","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"![image](https://example.com/out.png)"},"finish_reason":"stop"}]}'

        with (
            patch.object(routes, "_ensure_generation_handler", return_value=self.fake_handler),
            patch.object(routes, "_collect_non_stream_result", side_effect=_fake_collect),
        ):
            r1 = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-shot-0001"},
                json={
                    "model": "gemini-3.1-flash-image-landscape",
                    "messages": [{"role": "user", "content": "sunlit workshop"}],
                    "stream": False,
                },
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("X-Flow-Request-ID"), "req-shot-0001")
            self.assertIsNone(r1.headers.get("X-Idempotent-Replayed"))
            self.assertEqual(calls["count"], 1)

            # Exact retry replays cached payload without invoking handler again
            r2 = self.client.post(
                "/v1/chat/completions",
                headers={"Idempotency-Key": "req-shot-0001"},
                json={
                    "model": "gemini-3.1-flash-image-landscape",
                    "messages": [{"role": "user", "content": "sunlit workshop"}],
                    "stream": False,
                },
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.headers.get("X-Idempotent-Replayed"), "true")
            self.assertEqual(r2.json(), r1.json())
            self.assertEqual(calls["count"], 1)

            # Reuse of same key with different prompt fails with 409 Conflict
            r_conflict = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-shot-0001"},
                json={
                    "model": "gemini-3.1-flash-image-landscape",
                    "messages": [{"role": "user", "content": "different prompt"}],
                    "stream": False,
                },
            )
            self.assertEqual(r_conflict.status_code, 409)
            self.assertEqual(calls["count"], 1)

            # GET /v1/generations/{request_id} returns completed record
            r_get = self.client.get("/v1/generations/req-shot-0001")
            self.assertEqual(r_get.status_code, 200)
            body = r_get.json()
            self.assertEqual(body["status"], "completed")
            self.assertIn("choices", body)

            # Stream=true with X-Flow-Request-ID is rejected with 400
            r_stream = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-stream-0001"},
                json={
                    "model": "gemini-3.1-flash-image-landscape",
                    "messages": [{"role": "user", "content": "sunlit workshop"}],
                    "stream": True,
                },
            )
            self.assertEqual(r_stream.status_code, 400)

    def test_transient_errors_are_not_cached_by_idempotency_store(self):
        store = IdempotencyStore(None)
        attempts = {"n": 0}

        async def _flaky():
            attempts["n"] += 1
            if attempts["n"] == 1:
                return 503, {"error": {"message": "upstream busy", "status_code": 503}}
            return 200, {"url": "https://example.com/ok.mp4"}

        async def _run():
            s1, _, rep1 = await store.execute(
                request_id="req-retry-0001",
                endpoint="/v1/chat/completions",
                fingerprint="fp-1",
                compute=_flaky,
            )
            self.assertEqual((s1, rep1), (503, False))
            self.assertIsNone(store.lookup("req-retry-0001"))

            s2, p2, rep2 = await store.execute(
                request_id="req-retry-0001",
                endpoint="/v1/chat/completions",
                fingerprint="fp-1",
                compute=_flaky,
            )
            self.assertEqual((s2, rep2, p2["url"]), (200, False, "https://example.com/ok.mp4"))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
