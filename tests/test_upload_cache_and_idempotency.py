import asyncio
import json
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

    def test_streaming_chat_completion_idempotency_replay_conflict_and_lookup(self):
        stream_calls = {"count": 0}

        async def _fake_stream(*args, **kwargs):
            stream_calls["count"] += 1
            yield 'data: {"choices":[{"index":0,"delta":{"reasoning_content":"生成进度: 45%\\n"},"finish_reason":null}]}\n\n'
            yield 'data: {"choices":[{"index":0,"delta":{"content":"<video src=\'https://example.com/v.mp4\' controls></video>"},"finish_reason":"stop"}]}\n\n'
            yield "data: [DONE]\n\n"

        with (
            patch.object(routes, "_ensure_generation_handler", return_value=self.fake_handler),
            patch.object(routes, "_iterate_openai_stream", side_effect=_fake_stream),
        ):
            r_stream = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-stream-0001"},
                json={
                    "model": "omni-1.2-flash-8s-portrait",
                    "messages": [{"role": "user", "content": "sunlit workshop"}],
                    "stream": True,
                },
            )
            self.assertEqual(r_stream.status_code, 200)
            self.assertEqual(r_stream.headers.get("X-Flow-Request-ID"), "req-stream-0001")
            self.assertIsNone(r_stream.headers.get("X-Idempotent-Replayed"))
            self.assertIn("生成进度: 45%", r_stream.text)
            self.assertIn("https://example.com/v.mp4", r_stream.text)
            self.assertEqual(stream_calls["count"], 1)

            # GET /v1/generations/{request_id} retrieves persisted stream result
            r_get = self.client.get("/v1/generations/req-stream-0001")
            self.assertEqual(r_get.status_code, 200)
            rec = r_get.json()
            self.assertEqual(rec["status"], "completed")
            self.assertIn("https://example.com/v.mp4", rec["choices"][0]["message"]["content"])

            # Identical streaming retry replays cached result without re-calling handler
            r_replay = self.client.post(
                "/v1/chat/completions",
                headers={"Idempotency-Key": "req-stream-0001"},
                json={
                    "model": "omni-1.2-flash-8s-portrait",
                    "messages": [{"role": "user", "content": "sunlit workshop"}],
                    "stream": True,
                },
            )
            self.assertEqual(r_replay.status_code, 200)
            self.assertEqual(r_replay.headers.get("X-Idempotent-Replayed"), "true")
            self.assertIn("https://example.com/v.mp4", r_replay.text)
            self.assertEqual(stream_calls["count"], 1)

            # Mismatched stream request payload with same key fails with 409 Conflict
            r_conflict = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-stream-0001"},
                json={
                    "model": "omni-1.2-flash-8s-portrait",
                    "messages": [{"role": "user", "content": "different video prompt"}],
                    "stream": True,
                },
            )
            self.assertEqual(r_conflict.status_code, 409)
            self.assertEqual(stream_calls["count"], 1)

    def test_openai_images_upsample_by_request_id(self):
        token_obj = SimpleNamespace(
            id=1,
            at="cookie-at",
            google_cookies="SID=1",
            user_paygate_tier="PAYGATE_TIER_TWO",
        )
        fake_handler = SimpleNamespace(
            db=SimpleNamespace(db_path=self.db_path),
            file_cache=SimpleNamespace(
                cache_dir=Path(self._tmpdir.name),
                cache_base64_image=AsyncMock(return_value="up_4k.jpg"),
            ),
            flow_client=SimpleNamespace(
                upsample_image=AsyncMock(return_value="https://flow-content.google/up/4k.png"),
            ),
            token_manager=SimpleNamespace(
                ensure_valid_token=AsyncMock(return_value=token_obj),
                ensure_project_exists=AsyncMock(return_value=PROJ_1),
            ),
            load_balancer=SimpleNamespace(
                select_token=AsyncMock(return_value=token_obj),
            ),
            _get_base_url=lambda _st=None: "http://testserver",
        )

        async def _fake_collect(*args, **kwargs):
            return json.dumps({
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"![Generated Image](https://flow-content.google/image/{MEDIA_1}?sig=1)",
                    },
                    "finish_reason": "stop",
                }],
            })

        with (
            patch.object(routes, "_ensure_generation_handler", return_value=fake_handler),
            patch.object(routes, "_collect_non_stream_result", side_effect=_fake_collect),
        ):
            r_src = self.client.post(
                "/v1/chat/completions",
                headers={"X-Flow-Request-ID": "req-img-src-1"},
                json={
                    "model": "gemini-3.0-pro-image-landscape",
                    "messages": [{"role": "user", "content": "mountain sunrise"}],
                    "stream": False,
                },
            )
            self.assertEqual(r_src.status_code, 200)

            r_up = self.client.post(
                "/v1/images/upsample",
                headers={"X-Flow-Request-ID": "req-img-up-4k"},
                json={"request_id": "req-img-src-1", "resolution": "4K"},
            )
            self.assertEqual(r_up.status_code, 200)
            up_body = r_up.json()
            self.assertEqual(up_body["resolution"], "4K")
            self.assertEqual(up_body["mediaId"], MEDIA_1)
            self.assertEqual(up_body["url"], "https://flow-content.google/up/4k.png")
            self.assertEqual(fake_handler.flow_client.upsample_image.await_count, 1)

            # Retry same upsample idempotency key replays without re-invoking Flow upsample
            r_up_replay = self.client.post(
                "/v1/images/upsample",
                headers={"Idempotency-Key": "req-img-up-4k"},
                json={"request_id": "req-img-src-1", "resolution": "4K"},
            )
            self.assertEqual(r_up_replay.status_code, 200)
            self.assertEqual(r_up_replay.headers.get("X-Idempotent-Replayed"), "true")
            self.assertEqual(fake_handler.flow_client.upsample_image.await_count, 1)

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


class FlowTierThinkingAndFailoverRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_nzlxg_get_credits_decodes_ultra_and_plus_tiers(self):
        client = FlowClient(proxy_manager=None)
        client._current_rpc = AsyncMock(
            side_effect=[
                [25050, 2, 3, 3, None, 25050, [1799665867]],
                [900, 1, 2, 2, None, 900, [1797671834, 975000000]],
                [920],
            ]
        )
        ultra = await client.get_credits("at", google_cookies="SID=1", token_id=18)
        plus = await client.get_credits("at", google_cookies="SID=2", token_id=6)
        legacy = await client.get_credits("at", google_cookies="SID=3", token_id=9)

        self.assertEqual((ultra["credits"], ultra["userPaygateTier"]), (25050, "PAYGATE_TIER_TWO"))
        self.assertEqual((plus["credits"], plus["userPaygateTier"]), (900, "PAYGATE_TIER_ONE"))
        self.assertEqual((legacy["credits"], legacy["userPaygateTier"]), (920, "PAYGATE_TIER_ONE"))

    async def test_thinking_high_and_low_translate_to_beluga_thinking_med_wire_key(self):
        client = FlowClient(proxy_manager=None)
        client._get_runtime_config = lambda: SimpleNamespace(
            flow_max_retries=1,
            flow_image_request_timeout=30,
        )
        client._frontend_cookie = AsyncMock(return_value="cookie")
        client._resolve_flow_frontend_cookie_storage = AsyncMock(return_value="SID=1")
        client._get_recaptcha_token = AsyncMock(return_value=("CAP-1", None))
        client._current_rpc = AsyncMock(return_value={"ok": True})
        client._normalize_frontend_image_generation_response = lambda payload: {"media": ["m1"]}
        client._notify_browser_captcha_request_finished = AsyncMock()

        await client.generate_image(
            "at",
            PROJ_1,
            "snow ridge",
            "BELUGA_THINKING_HIGH",
            "IMAGE_ASPECT_RATIO_PORTRAIT",
            image_resolution="2k",
            token_id=18,
        )
        req_high = client._current_rpc.call_args.kwargs["argument"][1][0]
        self.assertEqual(req_high[5], "BELUGA_THINKING_MED")
        self.assertEqual(req_high[14], 4)  # high thinking enum
        self.assertEqual(req_high[17], 2)  # native 2k

        client._current_rpc.reset_mock()
        await client.generate_image(
            "at",
            PROJ_1,
            "snow ridge",
            "BELUGA_THINKING_LOW",
            "IMAGE_ASPECT_RATIO_LANDSCAPE",
            token_id=6,
        )
        req_low = client._current_rpc.call_args.kwargs["argument"][1][0]
        self.assertEqual(req_low[5], "BELUGA_THINKING_MED")
        self.assertEqual(req_low[14], 2)  # low thinking enum

    async def test_native_2k_fast_fails_and_handle_generation_fails_over_on_access_denied(self):
        from src.services.generation_handler import GenerationHandler
        from src.services.load_balancer import LoadBalancer
        from unittest.mock import MagicMock

        tok_denied = SimpleNamespace(
            id=6,
            at="at-6",
            email="user6@example.com",
            user_paygate_tier="PAYGATE_TIER_ONE",
            image_enabled=True,
            video_enabled=True,
            credits=900,
            image_concurrency=-1,
            video_concurrency=-1,
            google_cookies="SID=6",
        )
        tok_ok = SimpleNamespace(
            id=18,
            at="at-18",
            email="user18@example.com",
            user_paygate_tier="PAYGATE_TIER_ONE",
            image_enabled=True,
            video_enabled=True,
            credits=25050,
            image_concurrency=-1,
            video_concurrency=-1,
            google_cookies="SID=18",
        )
        token_manager = MagicMock()
        token_manager.get_active_tokens = AsyncMock(return_value=[tok_denied, tok_ok])
        token_manager.ensure_valid_token = AsyncMock(side_effect=lambda t: t)
        token_manager.ensure_project_exists = AsyncMock(return_value=PROJ_1)
        token_manager.record_error = AsyncMock()
        token_manager.record_usage = AsyncMock()
        token_manager.record_success = AsyncMock()

        lb = LoadBalancer(token_manager)
        lb._check_extension_route = AsyncMock(return_value=(True, ""))

        flow_client = MagicMock()
        flow_client.prefill_remote_browser_pool = AsyncMock()
        flow_client._get_retry_reason = MagicMock(return_value=None)
        flow_client.upsample_image = AsyncMock()

        async def _fake_gen(*, token_id=None, **kwargs):
            if token_id == 6:
                raise RuntimeError("Flow frontend RPC rejected: rpc=ogiZ0b, error=PUBLIC_ERROR_MODEL_ACCESS_DENIED")
            return (
                {"media": [{"name": "m-ok", "image": {"generatedImage": {"fifeUrl": "https://flow-content.google/image/ok.png"}}}]},
                "SESS-18",
                {},
            )

        flow_client.generate_image = AsyncMock(side_effect=_fake_gen)

        handler = GenerationHandler.__new__(GenerationHandler)
        handler.token_manager = token_manager
        handler.load_balancer = lb
        handler.flow_client = flow_client
        handler.file_cache = MagicMock()
        handler.file_cache.download_and_cache = AsyncMock(return_value="ok.png")
        handler._log_request = AsyncMock(return_value=1)
        handler._update_request_log_progress = AsyncMock()
        handler._get_base_url = lambda _s=None: "http://localhost:8000"

        with (
            patch("src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4),
            patch("src.services.generation_handler.record_generation_result"),
            patch("src.services.generation_handler.config") as cfg,
        ):
            cfg.cache_enabled = False
            cfg.flow_max_retries = 1
            chunks = [
                c
                async for c in handler.handle_generation(
                    "gemini-3.1-flash-image-thinking-high-portrait-2k",
                    "alpine ridge",
                    stream=False,
                )
            ]

        self.assertEqual(len(chunks), 1)
        self.assertIn("https://flow-content.google/image/ok.png", chunks[0])
        # Token #6 must fail-fast ONCE on native_2k (not double-try generate_image), then fail over to Token #18
        self.assertEqual(flow_client.generate_image.await_count, 2)
        self.assertEqual([c.kwargs["token_id"] for c in flow_client.generate_image.call_args_list], [6, 18])
        token_manager.record_error.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
