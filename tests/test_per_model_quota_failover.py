import asyncio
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
        token_manager.record_usage.assert_awaited_once_with(2, is_video=True)
        token_manager.record_success.assert_awaited_once_with(2)
        handler._log_request.assert_awaited_once()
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

    async def test_pre_upload_skip_classifies_generic_vs_per_model_cooldown(self):
        # Case 1: generic scope-level USER_QUOTA_REACHED must NOT be mislabeled as per-model daily quota
        handler, lb, _ = _make_handler([_make_token(1, credits=0)])
        handler.flow_client.upload_image = AsyncMock(return_value="media-1")

        async def mark_generic_during_project(token_id):
            lb.mark_quota_cooldown(token_id, "video", credits=0)
            return f"project-{token_id}"

        handler.token_manager.ensure_project_exists = AsyncMock(
            side_effect=mark_generic_during_project
        )

        with patch("src.services.generation_handler.record_generation_result"):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo-3.1-lite-i2v-6s-landscape",
                    "animate",
                    images=[b"start-frame"],
                    stream=False,
                )
            ]

        handler.flow_client.upload_image.assert_not_awaited()
        err_msg = json.loads(chunks[-1])["error"]["message"]
        self.assertIn("PUBLIC_ERROR_USER_QUOTA_REACHED", err_msg)
        self.assertNotIn("PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED", err_msg)
        self.assertIn("#1 配额耗尽", err_msg)
        self.assertNotIn("每日模型限额", err_msg)

        # Case 2: per-model cooldown reports PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED / 每日模型限额
        handler2, lb2, _ = _make_handler([_make_token(1)])
        handler2.flow_client.upload_image = AsyncMock(return_value="media-1")

        async def mark_per_model_during_project(token_id):
            lb2.mark_token_quota_exhausted(
                token_id, "video", model="veo-3.1-lite-i2v-6s-landscape"
            )
            return f"project-{token_id}"

        handler2.token_manager.ensure_project_exists = AsyncMock(
            side_effect=mark_per_model_during_project
        )

        with patch("src.services.generation_handler.record_generation_result"):
            chunks2 = [
                c
                async for c in handler2.handle_generation(
                    "veo-3.1-lite-i2v-6s-landscape",
                    "animate",
                    images=[b"start-frame"],
                    stream=False,
                )
            ]

        handler2.flow_client.upload_image.assert_not_awaited()
        err_msg2 = json.loads(chunks2[-1])["error"]["message"]
        self.assertIn("PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED", err_msg2)
        self.assertIn("#1 每日模型限额", err_msg2)


class VideoModelBucketSeparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_veo_tiers_and_operations_do_not_over_collapse(self):
        lb, _ = _make_load_balancer([_make_token(1)])

        # Exhaust veo-3.1-quality -> must NOT block fast, lite, ultra, or extend/r2v
        lb.mark_token_quota_exhausted(
            1, "video", model="veo-3.1-quality-8s-landscape"
        )
        self.assertTrue(
            lb.is_token_quota_exhausted(
                1, "video", model="veo-3.1-quality-8s-portrait"
            )
        )
        self.assertTrue(
            lb.is_token_quota_exhausted(
                1, "video", model="veo_3_1_t2v_portrait"
            )
        )
        for unaffected in (
            "veo-3.1-fast",
            "veo-3.1-fast-8s-landscape",
            "veo-3.1-lite",
            "veo-3.1-lite-i2v-6s-landscape",
            "veo_3_1_t2v_fast_ultra",
            "veo-3.1-quality-extend-8s-landscape",
            "veo-3.1-fast-r2v-8s-landscape",
        ):
            with self.subTest(unaffected=unaffected):
                self.assertFalse(
                    lb.is_token_quota_exhausted(1, "video", model=unaffected)
                )

        # Exhaust veo-3.1-fast-landscape -> groups landscape/portrait/4s/8s/resolution variants
        lb.clear_token_quota_exhausted(1)
        lb.mark_token_quota_exhausted(
            1, "video", model="veo-3.1-fast-landscape"
        )
        for same_fast_bucket in (
            "veo-3.1-fast-portrait",
            "veo-3.1-fast-4s-landscape",
            "veo-3.1-fast-8s-portrait",
            "veo_3_1_t2v_fast_landscape",
            "veo_3_1_t2v_fast_4k",
        ):
            with self.subTest(same_fast_bucket=same_fast_bucket):
                self.assertTrue(
                    lb.is_token_quota_exhausted(1, "video", model=same_fast_bucket)
                )
        for other_veo_bucket in (
            "veo-3.1-quality-8s-landscape",
            "veo-3.1-lite-8s-landscape",
            "veo_3_1_t2v_fast_ultra",
            "veo-3.1-fast-r2v-8s-landscape",
            "veo-3.1-fast-extend-8s-landscape",
        ):
            with self.subTest(other_veo_bucket=other_veo_bucket):
                self.assertFalse(
                    lb.is_token_quota_exhausted(1, "video", model=other_veo_bucket)
                )

    async def test_omni_1_2_and_omni_1_1_and_extend_are_separated(self):
        lb, _ = _make_load_balancer([_make_token(1)])

        lb.mark_token_quota_exhausted(
            1, "video", model="omni-1.2-flash-8s-landscape"
        )
        for same_omni_1_2 in (
            "omni-1.2-flash",
            "omni-1.2-flash-10s-portrait-360p",
            "omni",
            "omni_portrait",
            "macaron_cookie_t2v_8s",
        ):
            with self.subTest(same_omni_1_2=same_omni_1_2):
                self.assertTrue(
                    lb.is_token_quota_exhausted(1, "video", model=same_omni_1_2)
                )

        # omni-1.1 (abra*) and omni-1.2 extend must NOT be blocked
        for unaffected in (
            "omni-1.1-flash",
            "omni-1.1-flash-8s-landscape",
            "abra_t2v_8s",
            "omni-1.2-flash-extend-8s-landscape",
            "macaron_cookie_extend_8s",
        ):
            with self.subTest(unaffected=unaffected):
                self.assertFalse(
                    lb.is_token_quota_exhausted(1, "video", model=unaffected)
                )


class ProbeLeaseOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_quota_during_validation_blocks_selection_and_extend_redirect(self):
        for video in (False, True):
            with self.subTest(video=video):
                tokens = [_make_token(1), _make_token(2)] if video else [_make_token(1)]
                lb, manager = _make_load_balancer(tokens)
                model = "omni-1.2-flash-extend" if video else "nano-banana-3"
                scope = "video" if video else "image"

                async def validate(token):
                    lb.mark_token_quota_exhausted(1, scope, model=model, credits=0)
                    return token

                manager.ensure_valid_token.side_effect = validate
                picked = await lb.select_token(
                    for_image_generation=not video,
                    for_video_generation=video,
                    preferred_token_id=1 if video else None,
                    model=model,
                    track_pending=True,
                    skip_quota_exhausted=True,
                )
                self.assertIsNone(picked)
                manager.ensure_valid_token.assert_awaited_once_with(tokens[0])
                self.assertFalse(lb._image_pending or lb._video_pending)
                self.assertTrue(lb.is_token_quota_exhausted(1, scope, model=model))

    async def test_new_account_limit_or_replaced_probe_during_validation(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                lb, manager = _make_load_balancer([_make_token(1)])
                key = self._due_probe(lb)
                other = ("other", time.monotonic() + 60)

                async def validate(token):
                    if replace:
                        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
                        lb._quota_probe_inflight[key] = other
                    else:
                        lb.mark_token_quota_exhausted(1, "image")
                    return token

                manager.ensure_valid_token.side_effect = validate
                lease = {}
                picked = await lb.select_token(
                    for_image_generation=True,
                    model="nano-banana-3",
                    track_pending=True,
                    skip_quota_exhausted=True,
                    allow_quota_probe=True,
                    probe_lease_out=lease,
                )
                self.assertIsNone(picked)
                self.assertEqual(lease, {})
                self.assertEqual(lb._image_pending, {})
                self.assertEqual(
                    lb._quota_probe_inflight, {key: other} if replace else {}
                )

    async def test_later_probe_candidate_must_still_be_due(self):
        tokens = [_make_token(1), _make_token(2)]
        lb, manager = _make_load_balancer(tokens)
        model = "nano-banana-3"
        first = self._due_probe(lb)
        lb.mark_token_quota_exhausted(2, "image", model=model)
        lb._quota_last_probe[(2, first[1])] = lb._quota_last_probe[first]

        async def validate(token):
            lb.mark_token_quota_exhausted(2, "image", model=model)
            return None if token.id == 1 else token

        manager.ensure_valid_token.side_effect = validate
        picked = await lb.select_token(
            for_image_generation=True,
            model=model,
            skip_quota_exhausted=True,
            allow_quota_probe=True,
        )
        self.assertIsNone(picked)
        manager.ensure_valid_token.assert_awaited_once_with(tokens[0])
        self.assertEqual(lb._quota_probe_inflight, {})

    async def test_stale_balance_during_load_and_fresh_top_up(self):
        lb, manager = _make_load_balancer([_make_token(1)])
        model = "nano-banana-3"

        async def load(*args, **kwargs):
            lb.mark_token_quota_exhausted(1, "image", model=model, credits=0)
            return 0, None

        with patch.object(lb, "_get_token_load", side_effect=load):
            picked = await lb.select_token(
                for_image_generation=True, model=model, skip_quota_exhausted=True
            )
        self.assertIsNone(picked)
        self.assertTrue(lb.is_token_quota_exhausted(1, "image", model=model))
        manager.get_active_tokens.assert_awaited_once()
        manager.get_active_tokens.return_value = [_make_token(1, credits=50)]
        with patch("src.services.load_balancer.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 1
            picked = await lb.select_token(
                for_image_generation=True, model=model, skip_quota_exhausted=True
            )
        self.assertEqual(picked.id, 1)
        self.assertFalse(lb.is_token_quota_exhausted(1, "image", model=model))

    async def test_reason_preserves_quota_marked_during_active_token_read(self):
        lb, manager = _make_load_balancer([])

        async def read():
            lb.mark_token_quota_exhausted(1, "image", credits=0)
            return [_make_token(1)]

        manager.get_active_tokens.side_effect = read
        reason = await lb.get_unavailable_reason(for_image_generation=True)
        self.assertIn("配额", reason or "")
        self.assertTrue(lb.is_token_quota_exhausted(1, "image"))

    def test_old_credit_refresh_cannot_overwrite_a_newer_limit(self):
        lb, _ = _make_load_balancer([_make_token(1)])
        with patch("src.services.load_balancer.time") as clock:
            clock.monotonic.return_value = 100
            lb.mark_quota_cooldown(1, "video")
            clock.monotonic.return_value = 110
            lb.mark_quota_cooldown(1, "video", credits=50)
            lb.update_quota_credit_baseline(1, "video", credits=0, refresh_started=100)
            self.assertTrue(lb.is_token_quota_exhausted(1, "video", credits=50))
            self.assertFalse(lb.is_token_quota_exhausted(1, "video", credits=51))

    async def test_limit_during_reservation_releases_slot_pending_and_probe(self):
        lb, _ = _make_load_balancer([_make_token(1)])
        self._due_probe(lb)
        lb.concurrency_manager = AsyncMock()
        lb.concurrency_manager.get_image_inflight.return_value = 0
        lb.concurrency_manager.get_image_remaining.return_value = 1

        async def reserve(token_id):
            lb.mark_token_quota_exhausted(token_id, "image")
            return True

        lb.concurrency_manager.acquire_image.side_effect = reserve
        picked = await lb.select_token(
            for_image_generation=True,
            model="nano-banana-3",
            reserve=True,
            track_pending=True,
            skip_quota_exhausted=True,
            allow_quota_probe=True,
        )
        self.assertIsNone(picked)
        lb.concurrency_manager.release_image.assert_awaited_once_with(1)
        self.assertEqual(lb._image_pending, {})
        self.assertEqual(lb._quota_probe_inflight, {})

    def _due_probe(self, lb, model="nano-banana-3"):
        key = lb._quota_scope_key(1, "image", model)
        lb.mark_token_quota_exhausted(1, "image", model=model)
        lb._quota_last_probe[key] -= QUOTA_PROBE_INTERVAL_SECONDS + 5
        return key

    async def test_success_only_clears_still_owned_bucket(self):
        lb, _ = _make_load_balancer([_make_token(1)])
        model = "nano-banana-3"
        model_key = self._due_probe(lb)
        account_key = self._due_probe(lb, None)
        lease = {}
        await lb.select_token(
            for_image_generation=True,
            model=model,
            skip_quota_exhausted=True,
            allow_quota_probe=True,
            probe_lease_out=lease,
        )
        lb.mark_quota_cooldown(1, "image")
        lb.clear_cooldown_after_success(
            1, "image", model=model, lease_token=lease["lease_token"]
        )
        self.assertEqual(lb._quota_exhausted, {account_key})
        self.assertNotIn(model_key, lb._quota_cooldown)
        self.assertFalse(lb._quota_probe_inflight)

    async def test_late_success_preserves_replacement_probe_and_new_account_limit(self):
        for probing in (False, True):
            with self.subTest(probing=probing):
                handler, lb, manager = _make_handler([_make_token(1)])
                model = "nano-banana-3"
                if probing:
                    self._due_probe(lb)
                replacement = {}

                async def replace_limits(*args, **kwargs):
                    self._due_probe(lb)
                    await lb.select_token(
                        for_image_generation=True,
                        model=model,
                        skip_quota_exhausted=True,
                        allow_quota_probe=True,
                        probe_lease_out=replacement,
                    )
                    lb.mark_quota_cooldown(1, "image")
                    lb.mark_risk_cooldown(1, "image")

                manager.record_success.side_effect = replace_limits

                async def image(*args, generation_result, **kwargs):
                    handler._mark_generation_succeeded(generation_result)
                    yield "ok"

                handler._handle_image_generation = image
                chunks = [
                    c async for c in handler.handle_generation(model, "a", stream=False)
                ]
                self.assertEqual(chunks, ["ok"])
                self.assertEqual(
                    len(lb.get_token_quota_exhausted_keys(1, "image", model=model)), 2
                )
                self.assertTrue(
                    lb.is_quota_probe_active(
                        1, "image", model=model, lease_token=replacement["lease_token"]
                    )
                )
                self.assertNotIn((1, "image"), lb._risk_streak)

    async def test_old_balance_cannot_clear_new_cooldown_before_upload(self):
        token = _make_token(1, credits=1000)
        handler, lb, _ = _make_handler([token])
        lb.mark_quota_cooldown(1, "image", credits=0)
        with self.assertRaisesRegex(RuntimeError, "PUBLIC_ERROR_USER_QUOTA_REACHED"):
            handler._raise_if_token_quota_exhausted_before_upload(
                token, "image", model="nano-banana-3"
            )
        self.assertTrue(lb.is_token_quota_exhausted(1, "image"))

    async def test_long_video_can_confirm_recovery_until_another_probe_takes_over(self):
        lb, _ = _make_load_balancer([_make_token(1)])
        model = "omni-1.2-flash"
        key = lb._quota_scope_key(1, "video", model)
        lb.mark_token_quota_exhausted(1, "video", model=model)
        lb._quota_last_probe[key] -= QUOTA_PROBE_INTERVAL_SECONDS + 5
        lease = {}
        await lb.select_token(
            for_video_generation=True, model=model, skip_quota_exhausted=True,
            allow_quota_probe=True, probe_lease_out=lease,
        )
        owner = lease["lease_token"]
        lb._quota_probe_inflight[key] = (owner, time.monotonic() - 1)
        self.assertFalse(lb.is_quota_probe_active(1, "video", model=model))
        lb.clear_cooldown_after_success(1, "video", model=model, lease_token=owner)
        self.assertFalse(lb.is_token_quota_exhausted(1, "video", model=model))

    async def test_probe_cannot_upload_after_account_quota_changes(self):
        handler, lb, manager = _make_handler([_make_token(1)])
        self._due_probe(lb)

        async def mark_account_limit(token_id):
            lb.mark_quota_cooldown(token_id, "image")
            return "project-1"

        manager.ensure_project_exists.side_effect = mark_account_limit
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a", images=[b"ref"], stream=False
            )
        ]
        handler.flow_client.upload_image.assert_not_awaited()
        self.assertIn("error", json.loads(chunks[-1]))
        self.assertFalse(lb._quota_probe_inflight)

    async def test_cancel_at_selection_releases_pending_and_probe(self):
        handler, lb, _ = _make_handler([_make_token(1)])
        self._due_probe(lb)
        handler._update_request_log_progress.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            async for _ in handler.handle_generation(
                "nano-banana-3", "a", stream=False
            ):
                self.fail("Unexpected response after cancellation")
        self.assertEqual(
            handler._update_request_log_progress.call_args.kwargs["status_text"],
            "token_selected",
        )
        self.assertFalse(lb._image_pending)
        self.assertFalse(lb._quota_probe_inflight)

    async def test_refresh_failure_releases_pending_and_probe(self):
        token = _make_token(1)
        handler, lb, manager = _make_handler([token])
        self._due_probe(lb)
        manager.ensure_valid_token.side_effect = [token, None]
        chunks = [
            c
            async for c in handler.handle_generation("nano-banana-3", "a", stream=False)
        ]
        self.assertEqual(json.loads(chunks[-1])["error"]["status_code"], 503)
        self.assertFalse(lb._image_pending)
        self.assertFalse(lb._quota_probe_inflight)

    async def test_extend_quota_never_redirects_to_another_account(self):
        model = "omni-1.2-flash-extend"
        for cooled in (True, False):
            with self.subTest(cooled=cooled):
                handler, lb, _ = _make_handler([_make_token(1), _make_token(2)])
                handler._get_video_media_origin = AsyncMock(
                    return_value=(1, "original")
                )
                if cooled:
                    lb.mark_token_quota_exhausted(1, "video", model=model)
                submit = AsyncMock(side_effect=RuntimeError(PER_MODEL_QUOTA_ERROR))
                handler.flow_client.generate_video_extend = submit
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        model, "a", stream=False, video_media_id="media"
                    )
                ]
                self.assertIn("error", json.loads(chunks[-1]))
                self.assertEqual(
                    [
                        (c.kwargs["token_id"], c.kwargs["project_id"])
                        for c in submit.await_args_list
                    ],
                    [] if cooled else [(1, "original")],
                )

    async def test_concurrent_request_cannot_piggyback_or_release_another_probe_lease(
        self,
    ):
        handler, lb, token_manager = _make_handler([_make_token(1), _make_token(2)])
        uploaded_for_tokens = []
        probe_lease_a = {}

        async def fake_upload_image(*args, **kwargs):
            uploaded_for_tokens.append(kwargs.get("token_id"))
            return f"media-{kwargs.get('token_id')}"

        handler.flow_client.upload_image = AsyncMock(side_effect=fake_upload_image)
        handler.flow_client.generate_image = AsyncMock(
            return_value=(
                {
                    "media": [
                        {"image": {"generatedImage": {"fifeUrl": "http://img-t2"}}}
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

        # Request B picks token 1 BEFORE cooldown (not a probe). While Request B prepares
        # its project, token 1 enters cooldown AND concurrent Request A claims a probe lease on token 1.
        async def simulate_concurrent_cooldown_and_probe_a(token_id):
            if token_id == 1:
                lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
                lb._quota_last_probe[(1, "image:nano-banana-3")] -= (
                    QUOTA_PROBE_INTERVAL_SECONDS + 5
                )
                # Request A claims a probe lease on token 1 (exclude token 2 so all candidates are cooled)
                probed = await lb.select_token(
                    for_image_generation=True,
                    model="nano-banana-3",
                    exclude_token_ids={2},
                    skip_quota_exhausted=True,
                    allow_quota_probe=True,
                    probe_lease_out=probe_lease_a,
                )
                self.assertIsNotNone(probed)
                self.assertEqual(probed.id, 1)
                self.assertTrue(bool(probe_lease_a.get("lease_token")))
            return f"project-{token_id}"

        token_manager.ensure_project_exists = AsyncMock(
            side_effect=simulate_concurrent_cooldown_and_probe_a
        )

        with patch("src.services.generation_handler.record_generation_result"), patch(
            "src.services.load_balancer.random.random", side_effect=[0.1, 0.9] * 4
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "nano-banana-3",
                    "normal concurrent request",
                    images=[b"ref-img"],
                    stream=False,
                )
            ]

        # Request B must NOT piggyback on Request A's probe to upload on token 1;
        # it skips upload on token 1 and succeeds on token 2.
        self.assertEqual(uploaded_for_tokens, [2])
        self.assertIn("http://img-t2", chunks[-1])

        # Request B's finally block must NOT have released Request A's probe lease!
        self.assertTrue(
            lb.is_quota_probe_active(
                1,
                "image",
                model="nano-banana-3",
                lease_token=probe_lease_a["lease_token"],
            )
        )

        # Mismatched lease token cannot release Request A's lease
        lb.release_quota_probe(
            1, "image", model="nano-banana-3", lease_token="someone-elses-token"
        )
        self.assertTrue(
            lb.is_quota_probe_active(
                1,
                "image",
                model="nano-banana-3",
                lease_token=probe_lease_a["lease_token"],
            )
        )

        # Request A's own lease token releases it cleanly
        lb.release_quota_probe(
            1,
            "image",
            model="nano-banana-3",
            lease_token=probe_lease_a["lease_token"],
        )
        self.assertFalse(lb.is_quota_probe_active(1, "image", model="nano-banana-3"))

    async def test_cleared_cooldown_during_select_await_does_not_resurrect_last_probe(
        self,
    ):
        lb, token_manager = _make_load_balancer([_make_token(1)])
        lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
        qkey = (1, "image:nano-banana-3")
        lb._quota_last_probe[qkey] -= QUOTA_PROBE_INTERVAL_SECONDS + 5

        async def clear_during_validation(token):
            lb.clear_token_quota_exhausted(1, "image", model="nano-banana-3")
            return token

        token_manager.ensure_valid_token = AsyncMock(side_effect=clear_during_validation)
        lease_out = {}
        picked = await lb.select_token(
            for_image_generation=True,
            model="nano-banana-3",
            skip_quota_exhausted=True,
            allow_quota_probe=True,
            probe_lease_out=lease_out,
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked.id, 1)
        self.assertNotIn(qkey, lb._quota_last_probe)
        self.assertNotIn(qkey, lb._quota_probe_inflight)
        self.assertEqual(lease_out, {})


if __name__ == "__main__":
    unittest.main()
