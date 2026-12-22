import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.generation_handler import GenerationHandler
from src.services.load_balancer import (
    PER_MODEL_QUOTA_COOLDOWN_SECONDS,
    QUOTA_PROBE_INTERVAL_SECONDS,
    LoadBalancer,
)


PER_MODEL_QUOTA_ERROR = (
    "Flow frontend RPC rejected: rpc=ogiZ0b, "
    "error=PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED"
)


def _make_token(token_id: int, credits: int = 1000):
    return SimpleNamespace(
        id=token_id,
        email=f"user{token_id}@example.com",
        at=f"at-{token_id}",
        google_cookies=None,
        user_paygate_tier="PAYGATE_TIER_TWO",
        image_enabled=True,
        video_enabled=True,
        credits=credits,
        image_concurrency=-1,
        video_concurrency=-1,
    )


def _make_load_balancer(tokens):
    token_manager = MagicMock()
    token_manager.get_active_tokens = AsyncMock(return_value=tokens)
    token_manager.ensure_valid_token = AsyncMock(side_effect=lambda t: t)
    token_manager.ensure_project_exists = AsyncMock(
        side_effect=lambda tid: f"project-{tid}"
    )
    token_manager.needs_at_refresh = MagicMock(return_value=False)
    token_manager.record_error = AsyncMock()
    token_manager.record_usage = AsyncMock()
    token_manager.record_success = AsyncMock()
    token_manager.refresh_credits = AsyncMock(return_value=50)

    lb = LoadBalancer(token_manager)
    lb._check_extension_route = AsyncMock(return_value=(True, ""))
    return lb, token_manager


def _make_handler(tokens):
    lb, token_manager = _make_load_balancer(tokens)
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.token_manager = token_manager
    handler.load_balancer = lb
    handler.flow_client = MagicMock()
    handler.flow_client.clear_request_fingerprint = MagicMock()
    handler.flow_client.prefill_remote_browser_pool = AsyncMock()
    handler.flow_client.upload_image = AsyncMock(
        side_effect=lambda *args, **kwargs: f"media-{kwargs.get('token_id')}"
    )
    handler.flow_client.upload_video = AsyncMock(
        side_effect=lambda *args, **kwargs: {
            "mediaId": f"vid-{kwargs.get('token_id')}",
            "durationSeconds": 4.0,
        }
    )
    handler.concurrency_manager = None
    handler.proxy_manager = None
    handler.db = None
    handler._log_request = AsyncMock(return_value=1)
    handler._update_request_log_progress = AsyncMock()
    return handler, lb, token_manager


class QuotaErrorDetectionAndNonBanTests(unittest.IsolatedAsyncioTestCase):
    def test_detects_all_quota_error_markers_and_skips_token_error_count(self):
        handler, _, _ = _make_handler([_make_token(1)])
        quota_errors = [
            "Flow RPC failed: PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED",
            "Flow RPC failed: PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED_UPGRADEABLE",
            "upstream error: DAILY_QUOTA_REACHED",
            "upstream error: USER_QUOTA_REACHED",
            "quota exceeded: PER_MODEL_DAILY_QUOTA",
            "Flow RPC failed: PUBLIC_ERROR_USER_QUOTA_REACHED",
        ]
        for msg in quota_errors:
            with self.subTest(msg=msg):
                err = RuntimeError(msg)
                self.assertTrue(handler._is_quota_exhausted_error(err))
                self.assertFalse(handler._should_count_token_error(err))
                self.assertFalse(handler._should_count_token_error(msg))

        # Per-model vs account-wide distinction
        self.assertTrue(
            handler._is_per_model_daily_quota_error(
                RuntimeError("PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED")
            )
        )
        self.assertTrue(
            handler._is_per_model_daily_quota_error(RuntimeError("DAILY_QUOTA_REACHED"))
        )
        self.assertTrue(
            handler._is_per_model_daily_quota_error(
                RuntimeError("PER_MODEL_DAILY_QUOTA")
            )
        )
        self.assertFalse(
            handler._is_per_model_daily_quota_error(
                RuntimeError("PUBLIC_ERROR_USER_QUOTA_REACHED")
            )
        )

    async def test_per_model_daily_quota_never_increments_token_error_count(self):
        handler, _, token_manager = _make_handler([_make_token(1)])

        for raised in (True, False):
            for err_text in (
                "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED",
                "DAILY_QUOTA_REACHED",
                "USER_QUOTA_REACHED",
                "PER_MODEL_DAILY_QUOTA",
            ):
                with self.subTest(raised=raised, err_text=err_text):
                    token_manager.record_error.reset_mock()
                    handler.load_balancer.clear_token_quota_exhausted(1)

                    async def fake_image(
                        token, *args, generation_result=None, **kwargs
                    ):
                        if raised:
                            raise RuntimeError(err_text)
                        handler._mark_generation_failed(generation_result, err_text)
                        yield handler._create_error_response(err_text)

                    handler._handle_image_generation = fake_image
                    with patch(
                        "src.services.generation_handler.record_generation_result"
                    ):
                        chunks = [
                            c
                            async for c in handler.handle_generation(
                                "nano-banana-3", "prompt", stream=False
                            )
                        ]
                    self.assertIn("error", json.loads(chunks[-1]))
                    token_manager.record_error.assert_not_awaited()


class PerModelBucketIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cooldown_isolates_by_model_and_media_bucket(self):
        lb, _ = _make_load_balancer([_make_token(1), _make_token(2)])

        duration = lb.mark_token_quota_exhausted(
            1, "image", model="nano-banana-3"
        )
        self.assertEqual(duration, PER_MODEL_QUOTA_COOLDOWN_SECONDS)

        # Same model family variants share the same bucket
        self.assertTrue(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))
        self.assertTrue(
            lb.is_token_quota_exhausted(
                1, "image", model="gemini-3.1-flash-image-thinking-low-portrait"
            )
        )

        # Different image model buckets on the same token are NOT blocked
        self.assertFalse(
            lb.is_token_quota_exhausted(
                1, "image", model="gemini-3.0-pro-image-landscape"
            )
        )
        self.assertFalse(
            lb.is_token_quota_exhausted(
                1, "image", model="gemini-3.1-flash-image-landscape"
            )
        )

        # Video scope on the same token is NOT blocked
        self.assertFalse(
            lb.is_token_quota_exhausted(
                1, "video", model="veo-3.1-lite-i2v-6s-landscape"
            )
        )

        # Token 2 is unaffected
        self.assertFalse(lb.is_token_quota_exhausted(2, "image", model="nano-banana-3"))

        # select_token skips token 1 for nano-banana-3 when skip_quota_exhausted=True
        picked_same = await lb.select_token(
            for_image_generation=True,
            model="gemini-3.1-flash-image-thinking-high-square",
            exclude_token_ids={2},
            skip_quota_exhausted=True,
            allow_quota_probe=False,
        )
        self.assertIsNone(picked_same)

        # select_token still picks token 1 for another image model
        picked_other = await lb.select_token(
            for_image_generation=True,
            model="gemini-3.0-pro-image-landscape",
            exclude_token_ids={2},
            skip_quota_exhausted=True,
            allow_quota_probe=False,
        )
        self.assertIsNotNone(picked_other)
        self.assertEqual(picked_other.id, 1)

        # select_token still picks token 1 for video models
        picked_video = await lb.select_token(
            for_video_generation=True,
            model="veo-3.1-lite-i2v-6s-landscape",
            exclude_token_ids={2},
            skip_quota_exhausted=True,
            allow_quota_probe=False,
        )
        self.assertIsNotNone(picked_video)
        self.assertEqual(picked_video.id, 1)

    async def test_success_on_other_model_does_not_clear_exhausted_model_bucket(self):
        handler, lb, _ = _make_handler([_make_token(1)])
        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")

        async def ok_image(token, *args, generation_result=None, **kwargs):
            handler._mark_generation_succeeded(generation_result)
            yield handler._create_completion_response("http://img-pro")

        handler._handle_image_generation = ok_image
        with patch("src.services.generation_handler.record_generation_result"):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "gemini-3.0-pro-image-landscape", "mountain", stream=False
                )
            ]

        self.assertIn("http://img-pro", chunks[-1])
        # nano-banana-3 must remain cooled down on token 1
        self.assertTrue(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))


class PerModelFailoverAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_automatic_failover_on_per_model_daily_quota_reached(self):
        handler, lb, token_manager = _make_handler([_make_token(1), _make_token(2)])
        attempted = []

        async def fake_image(token, *args, generation_result=None, **kwargs):
            attempted.append(token.id)
            if token.id == 1:
                raise RuntimeError(PER_MODEL_QUOTA_ERROR)
            handler._mark_generation_succeeded(generation_result)
            yield handler._create_completion_response(f"http://img-{token.id}")

        handler._handle_image_generation = fake_image
        with patch("src.services.generation_handler.record_generation_result"), patch(
            "src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3", "a cat", stream=False
                )
            ]

        self.assertEqual(attempted, [1, 2])
        self.assertIn("http://img-2", chunks[-1])
        self.assertNotIn("error", json.loads(chunks[-1]))
        token_manager.record_error.assert_not_awaited()
        token_manager.refresh_credits.assert_not_awaited()
        self.assertTrue(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))
        self.assertFalse(lb.is_token_quota_exhausted(2, "image", model="nano-banana-3"))

        # Subsequent request for the same model goes directly to token 2 without retrying token 1
        attempted.clear()
        with patch("src.services.generation_handler.record_generation_result"), patch(
            "src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4
        ):
            chunks2 = [
                c
                async for c in handler.handle_generation(
                    "gemini-3.1-flash-image-thinking-low-portrait",
                    "another cat",
                    stream=False,
                )
            ]
        self.assertEqual(attempted, [2])
        self.assertIn("http://img-2", chunks2[-1])

    async def test_probe_fallback_and_clearing_on_success(self):
        handler, lb, _ = _make_handler([_make_token(1), _make_token(2)])
        attempted = []
        fail_all = True

        async def fake_image(token, *args, generation_result=None, **kwargs):
            attempted.append(token.id)
            if fail_all:
                raise RuntimeError(PER_MODEL_QUOTA_ERROR)
            handler._mark_generation_succeeded(generation_result)
            yield handler._create_completion_response(f"http://recovered-{token.id}")

        handler._handle_image_generation = fake_image

        # Request 1 exhausts both tokens on nano-banana-3
        with patch("src.services.generation_handler.record_generation_result"):
            chunks1 = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3", "first", stream=False
                )
            ]
        self.assertEqual(sorted(attempted), [1, 2])
        self.assertIn("error", json.loads(chunks1[-1]))

        # Request 2 before probe interval fails fast without hitting either token
        attempted.clear()
        with patch("src.services.generation_handler.record_generation_result"):
            chunks2 = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3", "second", stream=False
                )
            ]
        self.assertEqual(attempted, [])
        err2 = json.loads(chunks2[-1])["error"]
        self.assertEqual(err2["status_code"], 503)
        self.assertIn("nano-banana-3", err2["message"])

        # Advance last-probe timestamp past QUOTA_PROBE_INTERVAL_SECONDS
        for key in list(lb._quota_last_probe):
            lb._quota_last_probe[key] -= QUOTA_PROBE_INTERVAL_SECONDS + 5

        fail_all = False
        attempted.clear()
        with patch("src.services.generation_handler.record_generation_result"):
            chunks3 = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3", "probe", stream=False
                )
            ]
        self.assertEqual(len(attempted), 1)
        recovered_id = attempted[0]
        self.assertIn(f"http://recovered-{recovered_id}", chunks3[-1])
        # Probe success clears cooldown on the recovered token
        self.assertFalse(
            lb.is_token_quota_exhausted(recovered_id, "image", model="nano-banana-3")
        )
        self.assertFalse(
            lb.is_quota_probe_active(recovered_id, "image", model="nano-banana-3")
        )

    async def test_cooldown_expires_automatically_after_ttl(self):
        lb, _ = _make_load_balancer([_make_token(1)])
        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3", seconds=60)
        self.assertTrue(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))

        # Simulate TTL expiry
        key = (1, "image:nano-banana-3")
        lb._quota_cooldown[key] = time.monotonic() - 1.0

        self.assertFalse(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))
        picked = await lb.select_token(
            for_image_generation=True,
            model="nano-banana-3",
            skip_quota_exhausted=True,
            allow_quota_probe=False,
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked.id, 1)

    async def test_select_token_backward_compatible_defaults(self):
        lb, _ = _make_load_balancer([_make_token(1), _make_token(2)])
        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
        lb.mark_token_quota_exhausted(2, "image", model="nano-banana-3")

        # With default skip_quota_exhausted=False, cooled tokens remain fallback candidates
        picked = await lb.select_token(
            for_image_generation=True,
            model="nano-banana-3",
        )
        self.assertIsNotNone(picked)
        self.assertIn(picked.id, {1, 2})


class PreUploadCooldownSkipTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_pre_upload_guard_skips_upload_and_fails_over(self):
        handler, lb, token_manager = _make_handler([_make_token(1), _make_token(2)])
        uploaded_for_tokens = []

        async def fake_upload_image(*args, **kwargs):
            uploaded_for_tokens.append(kwargs.get("token_id"))
            return f"media-{kwargs.get('token_id')}"

        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload_image)
        handler.flow_client.generate_image = AsyncMock(
            return_value=(
                {
                    "media": [
                        {"image": {"generatedImage": {"fifeUrl": "http://img-ok"}}}
                    ]
                },
                "session-2",
                {},
            )
        )
        handler.file_cache = SimpleNamespace(
            download_and_cache=AsyncMock(return_value="cached.png")
        )
        handler._get_base_url = MagicMock(return_value="http://localhost:8000")

        # Simulate a concurrent request exhausting token 1 while token 1 prepares its project
        async def mark_token_1_during_project_init(token_id):
            if token_id == 1:
                lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
            return f"project-{token_id}"

        token_manager.ensure_project_exists = AsyncMock(
            side_effect=mark_token_1_during_project_init
        )

        with patch("src.services.generation_handler.record_generation_result"), patch(
            "src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3",
                    "edit this",
                    images=[b"ref-image-1", b"ref-image-2"],
                    stream=False,
                )
            ]

        # Token 1 must NOT upload any images; failover uploads on token 2 and succeeds
        self.assertEqual(uploaded_for_tokens, [2, 2])
        self.assertIn("http://img-ok", chunks[-1])
        token_manager.record_error.assert_not_awaited()

    async def test_video_pre_upload_guard_skips_upload_and_fails_over(self):
        handler, lb, token_manager = _make_handler([_make_token(1), _make_token(2)])
        uploaded_for_tokens = []

        async def fake_upload_image(*args, **kwargs):
            uploaded_for_tokens.append(kwargs.get("token_id"))
            return f"media-{kwargs.get('token_id')}"

        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload_image)
        handler.flow_client.generate_video_start_image = AsyncMock(
            return_value={
                "direct_media": True,
                "video_url": "http://vid-ok",
                "media_id": "mid-2",
            }
        )
        handler.file_cache = SimpleNamespace(
            download_and_cache=AsyncMock(return_value="cached.mp4")
        )
        handler._get_base_url = MagicMock(return_value="http://localhost:8000")

        async def mark_token_1_during_project_init(token_id):
            if token_id == 1:
                lb.mark_token_quota_exhausted(
                    1, "video", model="veo-3.1-lite-i2v-6s-landscape"
                )
            return f"project-{token_id}"

        token_manager.ensure_project_exists = AsyncMock(
            side_effect=mark_token_1_during_project_init
        )

        with patch("src.services.generation_handler.record_generation_result"), patch(
            "src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo-3.1-lite-i2v-6s-landscape",
                    "animate frame",
                    images=[b"start-frame"],
                    stream=False,
                )
            ]

        self.assertEqual(uploaded_for_tokens, [2])
        self.assertIn("http://vid-ok", chunks[-1])
        token_manager.record_error.assert_not_awaited()

    async def test_active_quota_probe_is_allowed_to_upload_reference_images(self):
        handler, lb, _ = _make_handler([_make_token(1)])
        uploaded_for_tokens = []

        async def fake_upload_image(*args, **kwargs):
            uploaded_for_tokens.append(kwargs.get("token_id"))
            return "media-1"

        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload_image)
        handler.flow_client.generate_image = AsyncMock(
            return_value=(
                {
                    "media": [
                        {"image": {"generatedImage": {"fifeUrl": "http://probe-ok"}}}
                    ]
                },
                "session-probe",
                {},
            )
        )
        handler.file_cache = SimpleNamespace(
            download_and_cache=AsyncMock(return_value="probe.png")
        )
        handler._get_base_url = MagicMock(return_value="http://localhost:8000")

        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
        lb._quota_last_probe[(1, "image:nano-banana-3")] -= (
            QUOTA_PROBE_INTERVAL_SECONDS + 5
        )

        with patch("src.services.generation_handler.record_generation_result"):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3",
                    "probe with reference",
                    images=[b"ref-image"],
                    stream=False,
                )
            ]

        self.assertEqual(uploaded_for_tokens, [1])
        self.assertIn("http://probe-ok", chunks[-1])
        self.assertFalse(lb.is_token_quota_exhausted(1, "image", model="nano-banana-3"))


if __name__ == "__main__":
    unittest.main()
