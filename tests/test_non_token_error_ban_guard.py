import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.core.account_tiers import PAYGATE_TIER_TWO
from src.services.generation_handler import GenerationHandler
from src.services.load_balancer import LoadBalancer


class GenerationErrorAccountingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        token = SimpleNamespace(
            id=1,
            email="local@example.invalid",
            at="local",
            user_paygate_tier=PAYGATE_TIER_TWO,
            image_concurrency=-1,
            video_concurrency=-1,
        )
        self.manager = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="project"),
            record_error=AsyncMock(),
        )
        self.handler = GenerationHandler(
            flow_client=SimpleNamespace(
                clear_request_fingerprint=Mock(),
                prefill_remote_browser_pool=AsyncMock(),
            ),
            token_manager=self.manager,
            load_balancer=SimpleNamespace(
                select_token=AsyncMock(return_value=token),
                release_pending=AsyncMock(),
            ),
            db=None,
            concurrency_manager=None,
            proxy_manager=None,
        )
        self.handler._log_request = AsyncMock(return_value=1)
        self.handler._update_request_log_progress = AsyncMock()

    async def test_input_errors_keep_400_in_logs_without_counting_account_failures(
        self,
    ):
        validation_cases = [
            ("veo_3_1_interpolation_lite_landscape", None, None, "首尾帧模型需要"),
            (
                "veo-3.1-lite-r2v-8s-landscape",
                [b"1", b"2", b"3", b"4"],
                None,
                "多图视频模型最多支持",
            ),
            ("omni-1.2-flash", [b"1", b"2", b"3", b"4"], None, "Omni 模型最多支持"),
            ("omni-1.2-flash-extend", None, None, "视频续写需要提供源视频"),
            ("gemini-flow-layers", None, None, "图像拆图层需要至少提供"),
            ("gemini-flow-segments", None, None, "对象分割需要至少提供"),
        ]
        for model, images, media_id, message in validation_cases:
            with self.subTest(model=model):
                chunks = [
                    chunk
                    async for chunk in self.handler.handle_generation(
                        model,
                        "scene",
                        images=images,
                        video_media_id=media_id,
                        stream=False,
                    )
                ]
                error = json.loads(chunks[-1])["error"]
                self.assertIn(message, error["message"])
                self.assertEqual(error["status_code"], 400)
                self.assertEqual(self.handler._log_request.await_args.args[4], 400)
                self.manager.record_error.assert_not_awaited()

    async def test_late_limit_stops_generation_and_image_tools(self):
        for model, images, media in (
            ("gemini-flow-svg", [b"ref"], None),
            ("gemini-flow-layers", [b"ref"], None),
            ("gemini-flow-segments", [b"ref"], None),
            ("gemini-3.1-flash-image-landscape", None, None),
            ("omni", None, None),
            ("omni-1.2-flash-extend", None, "source"),
        ):
            with self.subTest(model=model):
                handler, lb, manager = self._with_balancer()
                scope = "video" if model.startswith("omni") else "image"

                async def prepare(token_id):
                    lb.mark_token_quota_exhausted(token_id, scope, model=model)
                    return "project"

                manager.ensure_project_exists.side_effect = prepare
                handler._get_video_media_origin = AsyncMock(return_value=(1, "project"))
                client = handler.flow_client
                client.upload_image = AsyncMock(return_value="uploaded")
                client.generate_image = AsyncMock()
                client.generate_video_text = AsyncMock()
                client.generate_video_extend = AsyncMock()
                chunks = [chunk async for chunk in handler.handle_generation(
                    model, "scene", images=images, video_media_id=media
                )]
                client.upload_image.assert_not_awaited()
                client.generate_image.assert_not_awaited()
                client.generate_video_text.assert_not_awaited()
                client.generate_video_extend.assert_not_awaited()
                self.assertIn("error", json.loads(chunks[-1]))
                manager.record_error.assert_not_awaited()
                self.assertFalse(lb._image_pending or lb._video_pending)

    def _with_balancer(self):
        token = self.manager.ensure_valid_token.return_value
        token.credits = 1000
        token.image_enabled = token.video_enabled = True
        self.manager.get_active_tokens = AsyncMock(return_value=[token])
        self.manager.needs_at_refresh = Mock(return_value=False)
        lb = LoadBalancer(self.manager)
        lb._check_extension_route = AsyncMock(return_value=(True, ""))
        self.handler.load_balancer = lb
        return self.handler, lb, self.manager

    async def test_cooldown_precedes_balance_refresh_and_survives_cancellation(self):
        handler, lb, manager = self._with_balancer()
        entered = asyncio.Event()

        async def refresh(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        manager.refresh_credits = refresh
        token = manager.ensure_valid_token.return_value
        task = asyncio.create_task(
            handler._record_quota_cooldown(token, "video", "omni", per_model=False)
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertTrue(lb.is_token_quota_exhausted(1, "video"))
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(lb.is_token_quota_exhausted(1, "video"))

    async def test_new_limit_while_uploading_stops_queued_uploads_and_submission(self):
        for model, operation in (
            ("gemini-flow-svg", "generate_svg_layers"),
            ("gemini-flow-layers", "decompose_image_layers"),
            ("gemini-flow-segments", "segment_image"),
            ("gemini-3.1-flash-image-landscape", "generate_image"),
            ("omni", "generate_video_reference_images"),
        ):
            with self.subTest(model=model):
                handler, lb, manager = self._with_balancer()
                client = handler.flow_client
                scope = "video" if model == "omni" else "image"

                async def upload(*args, **kwargs):
                    lb.mark_token_quota_exhausted(1, scope, model=model)
                    return "media"

                client.upload_image = AsyncMock(side_effect=upload)
                submit = AsyncMock()
                setattr(client, operation, submit)
                with patch.dict(os.environ, FLOW2API_UPLOAD_CONCURRENCY="1", FLOW2API_UPLOAD_CACHE_TTL_SECONDS="0"):
                    chunks = [c async for c in handler.handle_generation(
                        model, "scene", images=[b"first", b"second"]
                    )]
                client.upload_image.assert_awaited_once()
                submit.assert_not_awaited()
                manager.record_error.assert_not_awaited()
                self.assertIn("error", json.loads(chunks[-1]))

    async def test_quota_change_during_cache_lookup_stops_the_upload(self):
        handler, lb, _ = self._with_balancer()
        model = "gemini-3.1-flash-image-landscape"

        async def cache_miss(*args, **kwargs):
            lb.mark_token_quota_exhausted(1, "image", model=model)
            return None

        handler.db = SimpleNamespace(get_uploaded_image_cache=AsyncMock(side_effect=cache_miss))
        handler.flow_client.upload_image = AsyncMock(return_value="media")
        handler.flow_client.generate_image = AsyncMock()
        with patch.dict(os.environ, FLOW2API_UPLOAD_CACHE_TTL_SECONDS="60"):
            chunks = [chunk async for chunk in handler.handle_generation(
                model, "scene", images=[b"cache-miss-during-quota-change"]
            )]
        handler.db.get_uploaded_image_cache.assert_awaited_once()
        handler.flow_client.upload_image.assert_not_awaited()
        handler.flow_client.generate_image.assert_not_awaited()
        self.assertIn("error", json.loads(chunks[-1]))

    async def test_shared_upload_waiter_uses_its_own_model_limit(self):
        handler, lb, manager = self._with_balancer()
        token = manager.ensure_valid_token.return_value
        reading, finish = asyncio.Event(), asyncio.Event()

        async def cache_miss(*args, **kwargs):
            reading.set()
            await finish.wait()
            return None

        handler.db = SimpleNamespace(get_uploaded_image_cache=AsyncMock(side_effect=cache_miss))
        handler.flow_client.upload_image = AsyncMock(return_value="uploaded")

        async def upload(model):
            def check():
                handler._raise_if_token_quota_exhausted_before_upload(token, "image", model=model)

            return await handler._upload_image_cached(
                token=token, project_id="shared", image_bytes=b"shared-upload-quota",
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE", check_quota=check,
            )

        with patch.dict(os.environ, FLOW2API_UPLOAD_CACHE_TTL_SECONDS="60"):
            owner = asyncio.create_task(upload("nano-banana-3"))
            await asyncio.wait_for(reading.wait(), 2)
            waiter = asyncio.create_task(upload("gemini-3.0-pro-image-landscape"))
            await asyncio.sleep(0)
            lb.mark_token_quota_exhausted(1, "image", model="nano-banana-3")
            finish.set()
            with self.assertRaisesRegex(RuntimeError, "PER_MODEL_DAILY_QUOTA_REACHED"):
                await owner
            self.assertEqual(await asyncio.wait_for(waiter, 2), ("uploaded", False))
        handler.flow_client.upload_image.assert_awaited_once()

    async def test_upsample_poll_limit_keeps_the_original_video_model(self):
        handler, lb, manager = self._with_balancer()
        token = manager.ensure_valid_token.return_value
        handler.db = SimpleNamespace(update_task=AsyncMock())
        handler._record_video_media_origin = AsyncMock()
        handler._resolve_video_asset = AsyncMock(return_value={
            "video_url": "https://example.invalid/out.mp4", "video_media_id": "asset",
            "aspect_ratio": "landscape", "media_name": "video", "video_info": {}, "metadata": {},
        })
        original = {"operation": {"name": "original"}, "status": "MEDIA_GENERATION_STATUS_SUCCESSFUL"}
        failed = {"operation": {"name": "up", "error": {"code": "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED"}},
                  "status": "MEDIA_GENERATION_STATUS_FAILED"}
        handler.flow_client.upsample_video = AsyncMock(return_value={"operations": [failed]})
        handler.flow_client.check_video_status = AsyncMock(side_effect=[
            {"operations": [original]}, {"operations": [failed]},
        ])
        model = "veo-3.1-fast-4k"
        with patch("src.services.generation_handler.asyncio.sleep", new_callable=AsyncMock):
            chunks = [c async for c in handler._poll_video_result(
                token, "project", [original], False,
                upsample_config={"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"},
                quota_model=model,
            )]
        self.assertIn("error", json.loads(chunks[-1]))
        self.assertTrue(lb.is_token_quota_exhausted(1, "video", model=model))
        self.assertFalse(lb.is_token_quota_exhausted(1, "video", model="veo-3.1-quality"))

    async def test_poll_quota_records_scope_without_resubmitting_video(self):
        daily = "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED"
        for code, raised in ((daily, False), (daily, True), ("PUBLIC_ERROR_USER_QUOTA_REACHED", False)):
            with self.subTest(code=code, raised=raised):
                handler, lb, manager = self._with_balancer()
                handler.db = SimpleNamespace(create_task=AsyncMock(), update_task=AsyncMock())
                manager.refresh_credits = AsyncMock(return_value=0)
                client = handler.flow_client
                client.generate_video_text = AsyncMock(return_value={
                    "operations": [{"operation": {"name": "job"}}]
                })
                client.check_video_status = AsyncMock(
                    side_effect=RuntimeError(code) if raised else None,
                    return_value={"operations": [{
                        "operation": {"name": "job", "error": {"code": code, "message": "limit"}},
                        "status": "MEDIA_GENERATION_STATUS_FAILED",
                    }]},
                )
                with patch("src.services.generation_handler.asyncio.sleep", new_callable=AsyncMock):
                    chunks = [c async for c in handler.handle_generation("omni", "scene")]
                self.assertTrue(lb.is_token_quota_exhausted(1, "video", model="omni"))
                self.assertEqual(lb.is_token_quota_exhausted(1, "video", model="veo-3.1-lite"), code != daily)
                self.assertFalse(lb.is_token_quota_exhausted(1, "image"))
                client.generate_video_text.assert_awaited_once()
                client.check_video_status.assert_awaited_once()
                handler.db.update_task.assert_awaited_once()
                manager.record_error.assert_not_awaited()
                self.assertEqual(json.loads(chunks[-1])["error"]["status_code"], 502)

    async def test_transport_and_account_errors_on_both_failure_paths(self):
        cases = [
            (TimeoutError(), False),
            (ConnectionResetError(), False),
            (RuntimeError("Tunnel connection failed: 503 Service Unavailable"), False),
            (RuntimeError("curl: (6) Could not resolve host"), False),
            (RuntimeError("curl: (56) CONNECT tunnel failed"), False),
            (RuntimeError("HTTP Error 401: Unauthorized"), True),
            (RuntimeError("HTTP Error 403: Forbidden"), True),
            (RuntimeError("Unknown upstream error"), True),
        ]
        for error, should_count in cases:
            for raised in (True, False):
                if not raised and not str(error):
                    continue
                with self.subTest(error=repr(error), raised=raised):

                    async def fail(*args, **kwargs):
                        if raised:
                            raise error
                        self.handler._mark_generation_failed(
                            kwargs["generation_result"], str(error)
                        )
                        yield '{"error":"failed"}'

                    self.manager.record_error.reset_mock()
                    self.handler._handle_image_generation = fail
                    chunks = [
                        chunk
                        async for chunk in self.handler.handle_generation(
                            "nano-banana-3", "teapot", stream=False
                        )
                    ]
                    self.assertIn("error", json.loads(chunks[-1]))
                    self.assertEqual(
                        self.manager.record_error.await_count, int(should_count)
                    )

    async def test_polling_preserves_network_error_type_and_response_status(self):
        async def poll(token, project_id, *args, generation_result, **kwargs):
            async for event in self.handler._poll_video_result(
                token, project_id, [], False, generation_result=generation_result
            ):
                yield event

        self.handler._handle_video_generation = poll
        with patch(
            "src.services.generation_handler.asyncio.sleep", new_callable=AsyncMock
        ):
            for exc, count in (
                (TimeoutError(), 0),
                (ConnectionResetError(), 0),
                (RuntimeError("Unauthorized"), 1),
            ):
                with self.subTest(error=repr(exc)):
                    self.manager.record_error.reset_mock()
                    self.handler.flow_client.check_video_status = AsyncMock(
                        side_effect=exc
                    )
                    chunks = [
                        chunk
                        async for chunk in self.handler.handle_generation(
                            "veo-3.1-lite", "sea", stream=False
                        )
                    ]
                    self.assertEqual(
                        json.loads(chunks[-1])["error"]["status_code"], 502
                    )
                    self.assertEqual(self.manager.record_error.await_count, count)
                    self.assertEqual(self.handler._log_request.await_args.args[4], 502)
