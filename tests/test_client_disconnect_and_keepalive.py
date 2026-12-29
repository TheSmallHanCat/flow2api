import asyncio
import contextvars
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from src.api import routes
from src.core.database import Database
from src.core.models import (
    Token,
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
)
from src.services.generation_handler import GenerationHandler


class FakeDisconnectRequest:
    def __init__(self, headers=None, disconnect_after=None):
        self.headers = headers or {"host": "localhost", "x-forwarded-proto": "http"}
        self.url = SimpleNamespace(scheme="http")
        self.disconnected = False
        self.calls = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        if self.disconnect_after is not None and self.calls >= self.disconnect_after:
            self.disconnected = True
        return self.disconnected


class TestRequestDisconnectHelper(unittest.IsolatedAsyncioTestCase):
    async def test_is_request_disconnected_handles_none_mocks_and_errors(self):
        self.assertFalse(await routes._is_request_disconnected(None))
        self.assertFalse(
            await routes._is_request_disconnected(SimpleNamespace(headers={}))
        )
        # MagicMock/AsyncMock default return values are truthy mocks, not boolean True.
        self.assertFalse(await routes._is_request_disconnected(MagicMock()))
        async_req = SimpleNamespace(is_disconnected=AsyncMock())
        self.assertFalse(await routes._is_request_disconnected(async_req))

        broken_req = SimpleNamespace(
            is_disconnected=AsyncMock(side_effect=RuntimeError("boom"))
        )
        self.assertFalse(await routes._is_request_disconnected(broken_req))

        sync_true = SimpleNamespace(is_disconnected=lambda: True)
        self.assertTrue(await routes._is_request_disconnected(sync_true))

        async_true = SimpleNamespace(is_disconnected=AsyncMock(return_value=True))
        self.assertTrue(await routes._is_request_disconnected(async_true))


class TestSSEKeepaliveAndDisconnect(unittest.IsolatedAsyncioTestCase):
    async def test_sse_keepalive_emitted_while_sleeping_then_yields_payload(self):
        closed = False
        release_payload = asyncio.Event()

        async def slow_gen():
            nonlocal closed
            try:
                await release_payload.wait()
                yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            finally:
                closed = True

        req = FakeDisconnectRequest()
        items = []
        keepalive_count = 0
        with patch.dict(os.environ, {"FLOW2API_SSE_KEEPALIVE_SECONDS": "0.01"}):
            async for is_keepalive, chunk in routes._iter_with_keepalive(
                slow_gen(), raw_request=req
            ):
                items.append((is_keepalive, chunk))
                if is_keepalive:
                    keepalive_count += 1
                    if keepalive_count >= 2:
                        release_payload.set()

        keepalives = [chunk for is_ka, chunk in items if is_ka]
        payloads = [chunk for is_ka, chunk in items if not is_ka]
        self.assertGreaterEqual(len(keepalives), 2)
        self.assertTrue(all(k == ": keepalive\n\n" for k in keepalives))
        self.assertEqual(
            payloads, ['data: {"choices":[{"delta":{"content":"hello"}}]}\n\n']
        )
        self.assertTrue(closed)

    async def test_disconnect_check_interval_prefers_shared_env_with_legacy_fallback(self):
        with patch.dict(
            os.environ,
            {
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "0.25",
                "FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.75",
            },
            clear=False,
        ):
            self.assertEqual(routes._get_disconnect_check_interval(), 0.25)

        with patch.dict(
            os.environ,
            {
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "",
                "FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.75",
            },
            clear=False,
        ):
            self.assertEqual(routes._get_disconnect_check_interval(), 0.75)

    async def test_sse_openai_disconnect_cancels_and_closes_without_done(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        closed = asyncio.Event()

        async def hanging_gen(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield 'data: {"choices":[{"delta":{"content":"never"}}]}\n\n'
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                closed.set()

        fake_handler = SimpleNamespace(handle_generation=hanging_gen)
        req = FakeDisconnectRequest()

        async def trigger_disconnect():
            await started.wait()
            await asyncio.sleep(0.03)
            req.disconnected = True

        body = ChatCompletionRequest(
            model="gemini-3.1-flash-image-landscape",
            messages=[ChatMessage(role="user", content="draw a lighthouse")],
            stream=True,
        )

        with patch.object(routes, "generation_handler", fake_handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "15.0",
                "FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.02",
            },
        ):
            disc_task = asyncio.create_task(trigger_disconnect())
            try:
                response = await routes.create_chat_completion(body, req)
                chunks = [chunk async for chunk in response.body_iterator]
            finally:
                await disc_task

        self.assertTrue(cancelled.is_set())
        self.assertTrue(closed.is_set())
        self.assertFalse(any("[DONE]" in c for c in chunks))
        self.assertEqual(chunks, [])

    async def test_sse_gemini_disconnect_cancels_and_closes_generator(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def hanging_gen(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield 'data: {"choices":[{"delta":{"content":"never"}}]}\n\n'
            finally:
                closed.set()

        fake_handler = SimpleNamespace(handle_generation=hanging_gen)
        req = FakeDisconnectRequest()

        async def trigger_disconnect():
            await started.wait()
            await asyncio.sleep(0.03)
            req.disconnected = True

        gem_req = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="ocean")])]
        )

        with patch.object(routes, "generation_handler", fake_handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "0.02",
                "FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.02",
            },
        ):
            disc_task = asyncio.create_task(trigger_disconnect())
            try:
                response = await routes.stream_generate_content(
                    "gemini-3.1-flash-image-landscape", gem_req, req
                )
                chunks = [chunk async for chunk in response.body_iterator]
            finally:
                await disc_task

        self.assertTrue(closed.is_set())
        self.assertTrue(all(c == ": keepalive\n\n" for c in chunks))

    async def test_gemini_keepalive_during_slow_image_conversion(self):
        converting, finish = asyncio.Event(), asyncio.Event()

        async def generation(**kwargs):
            yield 'data: {"choices":[{"delta":{"content":"image"}}]}'

        async def convert(*args):
            converting.set()
            await finish.wait()
            return "converted"

        request = routes.NormalizedGenerationRequest(model="omni", prompt="", images=[])
        with (
            patch.object(routes, "generation_handler", SimpleNamespace(handle_generation=generation)),
            patch.object(routes, "_convert_openai_stream_chunk_to_gemini_event", convert),
            patch.dict(os.environ, FLOW2API_SSE_KEEPALIVE_SECONDS="0.02"),
        ):
            stream = routes._iterate_gemini_stream(request, "omni")
            try:
                first = asyncio.create_task(stream.__anext__())
                await asyncio.wait_for(converting.wait(), 1)
                self.assertTrue((await asyncio.wait_for(first, 0.5)).startswith(": keepalive"))
                finish.set()
                events = [chunk async for chunk in stream if not chunk.startswith(":")]
                self.assertEqual(events, ["converted"])
            finally:
                finish.set()
                await stream.aclose()

    async def test_item_ready_during_keepalive_send_is_delivered(self):
        ready = asyncio.Event()
        sent = asyncio.Event()

        async def stream():
            await ready.wait()
            sent.set()
            yield "terminal"

        iterator = routes._iter_with_keepalive(stream(), keepalive_interval=0.01)
        try:
            self.assertTrue((await iterator.__anext__())[0])
            ready.set()
            await asyncio.wait_for(sent.wait(), 1)
            self.assertEqual(await iterator.__anext__(), (False, "terminal"))
        finally:
            await iterator.aclose()

    async def test_iter_with_keepalive_early_break_closes_without_runtime_error(self):
        cancelled = asyncio.Event()
        closed = asyncio.Event()

        async def slow_gen():
            try:
                await asyncio.sleep(10.0)
                yield "never"
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                closed.set()

        stream = routes._iter_with_keepalive(
            slow_gen(), raw_request=None, keepalive_interval=0.02
        )
        got_keepalive = False
        try:
            async for is_ka, chunk in stream:
                if is_ka and chunk == ": keepalive\n\n":
                    got_keepalive = True
                    break
        finally:
            await stream.aclose()

        self.assertTrue(got_keepalive)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(closed.is_set())

    async def test_iter_with_keepalive_preserves_contextvars_across_yields_and_close(self):
        cv = contextvars.ContextVar("test_keepalive_ctx", default="unset")
        reset_ok = False

        async def multi_yield_gen():
            nonlocal reset_ok
            tok = cv.set("active")
            try:
                await asyncio.sleep(0.03)
                yield f"chunk-1:{cv.get()}"
                await asyncio.sleep(0.03)
                yield f"chunk-2:{cv.get()}"
            finally:
                cv.reset(tok)
                reset_ok = True

        req = FakeDisconnectRequest()
        items = []
        async for is_keepalive, payload in routes._iter_with_keepalive(
            multi_yield_gen(), raw_request=req, keepalive_interval=0.015
        ):
            if not is_keepalive:
                items.append(payload)

        self.assertEqual(items, ["chunk-1:active", "chunk-2:active"])
        self.assertTrue(reset_ok)
        self.assertEqual(cv.get(), "unset")


class TestNonStreamDisconnectCancellation(unittest.IsolatedAsyncioTestCase):
    async def test_non_stream_disconnect_cancels_generator_and_returns_499(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        closed = asyncio.Event()

        async def slow_gen(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield json.dumps({"choices": [{"message": {"content": "late"}}]})
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                closed.set()

        fake_handler = SimpleNamespace(handle_generation=slow_gen)
        req = FakeDisconnectRequest()

        async def trigger_disconnect():
            await started.wait()
            await asyncio.sleep(0.03)
            req.disconnected = True

        with patch.object(routes, "generation_handler", fake_handler), patch.dict(
            os.environ, {"FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.02"}
        ):
            disc_task = asyncio.create_task(trigger_disconnect())
            try:
                with self.assertRaises(HTTPException) as ctx:
                    await routes._collect_non_stream_result(
                        "gemini-3.1-flash-image-landscape",
                        "sunset",
                        [],
                        raw_request=req,
                    )
                self.assertEqual(ctx.exception.status_code, 499)
            finally:
                await disc_task

        self.assertTrue(cancelled.is_set())
        self.assertTrue(closed.is_set())

    async def test_non_stream_caller_cancellation_propagates_instead_of_499(self):
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_finished = asyncio.Event()

        async def slow_gen(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield "{}"
            finally:
                cleanup_started.set()
                await asyncio.sleep(0.1)
                cleanup_finished.set()

        fake_handler = SimpleNamespace(handle_generation=slow_gen)
        req = FakeDisconnectRequest()

        with patch.object(routes, "generation_handler", fake_handler), patch.dict(
            os.environ, {"FLOW2API_DISCONNECT_CHECK_SECONDS": "0.01"}
        ):
            task = asyncio.create_task(
                routes._collect_non_stream_result(
                    "gemini-3.1-flash-image-landscape",
                    "shutdown cancel",
                    [],
                    raw_request=req,
                )
            )
            await started.wait()
            req.disconnected = True
            await cleanup_started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        await asyncio.wait_for(cleanup_finished.wait(), timeout=1.0)

    async def test_non_stream_already_disconnected_short_circuits_before_generation(self):
        called = False

        async def should_not_run(**kwargs):
            nonlocal called
            called = True
            yield "{}"

        fake_handler = SimpleNamespace(handle_generation=should_not_run)
        req = FakeDisconnectRequest()
        req.disconnected = True

        with patch.object(routes, "generation_handler", fake_handler):
            with self.assertRaises(HTTPException) as ctx:
                await routes._collect_non_stream_result(
                    "gemini-3.1-flash-image-landscape",
                    "sunset",
                    [],
                    raw_request=req,
                )
            self.assertEqual(ctx.exception.status_code, 499)

        self.assertFalse(called)

    async def test_gemini_generate_content_returns_499_cancelled_payload_on_disconnect(self):
        req = FakeDisconnectRequest()
        req.disconnected = True
        fake_handler = SimpleNamespace(handle_generation=MagicMock())
        gem_req = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="cat")])]
        )

        with patch.object(routes, "generation_handler", fake_handler):
            response = await routes.generate_content(
                "gemini-3.1-flash-image-landscape", gem_req, req
            )

        self.assertEqual(response.status_code, 499)
        body = json.loads(response.body.decode("utf-8"))
        self.assertEqual(body["error"]["code"], 499)
        self.assertEqual(body["error"]["status"], "CANCELLED")

    async def test_mock_and_none_raw_request_backward_compatibility(self):
        async def fast_gen(**kwargs):
            if kwargs.get("stream"):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            else:
                yield json.dumps({"choices": [{"message": {"content": "ok"}}]})

        fake_handler = SimpleNamespace(handle_generation=fast_gen)
        with patch.object(routes, "generation_handler", fake_handler):
            for raw in (
                None,
                SimpleNamespace(headers={"host": "localhost"}),
                MagicMock(headers={"host": "localhost"}),
            ):
                out = await routes._collect_non_stream_result(
                    "gemini-3.1-flash-image-landscape",
                    "compat",
                    [],
                    raw_request=raw,
                )
                self.assertIn('"ok"', out)

                norm = routes.NormalizedGenerationRequest(
                    model="gemini-3.1-flash-image-landscape",
                    prompt="compat",
                    images=[],
                )
                stream_chunks = [
                    c
                    async for c in routes._iterate_openai_stream(
                        norm, base_url_override=None, raw_request=raw
                    )
                ]
                self.assertEqual(stream_chunks[-1], "data: [DONE]\n\n")
                self.assertTrue(any('"ok"' in c for c in stream_chunks))


class TerminalAccountingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.token = SimpleNamespace(
            id=17, at="local", email="worker@example.invalid",
            user_paygate_tier="PAYGATE_TIER_TWO", video_concurrency=1,
        )
        self.manager = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=self.token),
            ensure_project_exists=AsyncMock(return_value="project"),
            record_usage=AsyncMock(), record_success=AsyncMock(),
            record_error=AsyncMock(), persist_rotated_cookies=AsyncMock(),
        )
        self.balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=self.token),
            release_pending=AsyncMock(), clear_cooldown_after_success=MagicMock(),
        )
        self.client = SimpleNamespace(
            prefill_remote_browser_pool=AsyncMock(),
            generate_video_text=AsyncMock(return_value={
                "direct_media": True, "video_url": "https://example.invalid/out.mp4",
            }),
        )
        self.handler = GenerationHandler(
            flow_client=self.client, token_manager=self.manager,
            load_balancer=self.balancer, db=None, concurrency_manager=None, proxy_manager=None,
        )
        self.handler._log_request = AsyncMock(return_value=42)
        self.handler._update_request_log_progress = AsyncMock()

    async def _consume(self, model, *, stream=True):
        return [part async for part in self.handler.handle_generation(model, "sample", stream=stream)]

    async def test_cancel_between_usage_and_success_finishes_once(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def settle(_):
            entered.set()
            await finish.wait()

        async def completed(*args, generation_result, **kwargs):
            self.handler._mark_generation_succeeded(generation_result)
            yield self.handler._create_stream_chunk("done", finish_reason="stop")

        self.manager.record_success.side_effect = settle
        self.handler._handle_image_generation = completed
        task = asyncio.create_task(self._consume("gemini-3.1-flash-image-landscape"))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.manager.record_usage.assert_awaited_once_with(17, is_video=False)
        self.manager.record_success.assert_awaited_once_with(17)
        self.balancer.release_pending.assert_awaited_once()
        self.assertEqual(self.handler._log_request.await_count, 2)
        self.assertEqual(self.handler._log_request.await_args.args[4], 200)

    async def test_gemini_error_close_preserves_original_status(self):
        model = "gemini-flow-layers"
        req = routes.NormalizedGenerationRequest(model=model, prompt="", images=[])
        with patch.object(routes, "generation_handler", self.handler):
            events = [chunk async for chunk in routes._iterate_gemini_stream(req, model)]
        self.assertEqual(json.loads(events[-1][6:])["error"]["code"], 400)
        self.assertEqual(self.handler._log_request.await_args.args[4], 400)
        self.manager.record_usage.assert_not_awaited()
        self.manager.record_error.assert_not_awaited()
        self.balancer.release_pending.assert_awaited_once()

    async def test_invalid_token_finalizes_started_log(self):
        self.manager.ensure_valid_token.return_value = None
        await self._consume("gemini-3.1-flash-image-landscape")
        self.assertEqual(self.handler._log_request.await_count, 2)
        self.assertEqual(self.handler._log_request.await_args.args[4], 503)
        self.assertEqual(self.handler._log_request.await_args.kwargs["log_id"], 42)
        self.balancer.release_pending.assert_awaited_once()

    async def test_close_during_retry_notice_finishes_log(self):
        async def rejected(*args, **kwargs):
            raise RuntimeError("PUBLIC_ERROR_USER_QUOTA_REACHED")
            yield

        self.manager.refresh_credits = AsyncMock(return_value=0)
        self.balancer.mark_quota_cooldown = MagicMock()
        self.balancer.update_quota_credit_baseline = MagicMock()
        self.handler._handle_image_generation = rejected
        gen = self.handler.handle_generation(
            "gemini-3.1-flash-image-landscape", "sample", stream=True
        )
        async for _ in gen:
            if self.balancer.mark_quota_cooldown.called:
                await gen.aclose()
                break
        self.assertEqual(self.handler._log_request.await_count, 2)
        self.assertEqual(self.handler._log_request.await_args.args[4], 499)
        self.assertEqual(self.handler._log_request.await_args.kwargs["log_id"], 42)
        self.balancer.release_pending.assert_awaited_once()
        self.balancer.select_token.assert_awaited_once()

    async def test_cancel_during_initial_log_write_closes_the_same_log(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def write(*args, **kwargs):
            if kwargs.get("status_code") == 102:
                started.set()
                await finish.wait()
            return 42

        self.handler._log_request.side_effect = write
        task = asyncio.create_task(self._consume("gemini-3.1-flash-image-landscape"))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.handler._log_request.await_count, 2)
        self.assertEqual(self.handler._log_request.await_args.args[4], 499)
        self.assertEqual(self.handler._log_request.await_args.kwargs["log_id"], 42)
        self.balancer.select_token.assert_not_awaited()

    async def test_cancelled_polling_finishes_only_processing_video_tasks(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(os.path.join(folder, "jobs.db"))
            await db.init_db()
            self.token.id = await db.add_token(Token(st="local", email=self.token.email))
            self.handler.db = db
            for completed in (False, True):
                job_id = f"video-{completed}"
                self.client.generate_video_text.return_value = {
                    "operations": [{"operation": {"name": job_id}}]
                }
                polling = asyncio.Event()

                async def poll(*args, **kwargs):
                    if completed:
                        await db.update_task(job_id, status="completed", result_urls=["result"])
                    polling.set()
                    await asyncio.Event().wait()
                    yield

                self.handler._poll_video_result = poll
                task = asyncio.create_task(self._consume("omni", stream=False))
                await asyncio.wait_for(polling.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                row = await db.get_task(job_id)
                if completed:
                    self.assertEqual(row.status, "completed")
                    self.assertEqual(row.result_urls, ["result"])
                    self.assertIsNone(row.error_message)
                else:
                    self.assertEqual(row.status, "failed")
                    self.assertIn("轮询", row.error_message)
                    self.assertIsNotNone(row.completed_at)
            await db.close()
        self.manager.record_error.assert_not_awaited()

    async def test_video_input_errors_survive_close_after_first_notice(self):
        for model, images, videos, notice in (
            ("omni", [b"a"] * 4, None, "Omni 模型最多支持"),
            ("veo_3_1_interpolation_lite_landscape", None, None, "首尾帧模型需要"),
            ("veo-3.1-lite-r2v-8s-landscape", [b"a"] * 4, None, "多图视频模型最多支持"),
            ("omni-1.2-flash-extend", None, None, "视频续写需要提供"),
            ("omni", None, [b"a", b"b"], "仅支持 1 个源视频"),
        ):
            with self.subTest(model=model, notice=notice):
                self.handler._log_request.reset_mock()
                gen = self.handler.handle_generation(
                    model, "sample", images=images, source_videos=videos, stream=True
                )
                async for part in gen:
                    if notice in part:
                        await gen.aclose()
                        break
                else:
                    self.fail("Expected an input validation notice")
                self.assertEqual(self.handler._log_request.await_count, 2)
                self.assertEqual(self.handler._log_request.await_args.args[4], 400)
                self.assertEqual(self.handler._log_request.await_args.kwargs["log_id"], 42)
        self.manager.record_error.assert_not_awaited()
        self.manager.record_usage.assert_not_awaited()

    async def test_video_poll_errors_survive_close_after_first_notice(self):
        self.handler.db = SimpleNamespace(
            create_task=AsyncMock(), update_task=AsyncMock(), interrupt_video_polling=AsyncMock()
        )
        self.client.generate_video_text.return_value = {
            "operations": [{"operation": {"name": "job"}}]
        }
        for upstream, expected in (
            ("PUBLIC_ERROR_UNSAFE_GENERATION", 400),
            ("ERROR_RENDER_FAILED", 502),
            (TimeoutError("timeout"), 502),
        ):
            with self.subTest(upstream=upstream):
                self.handler._log_request.reset_mock()
                self.manager.record_error.reset_mock()
                failure = {
                    "status": "MEDIA_GENERATION_STATUS_FAILED",
                    "operation": {"name": "job", "error": {"code": str(upstream), "message": "failed"}},
                }
                self.client.check_video_status = AsyncMock(
                    side_effect=upstream if isinstance(upstream, Exception) else None,
                    return_value={"operations": [failure]},
                )
                with patch("src.services.generation_handler.asyncio.sleep", new_callable=AsyncMock):
                    gen = self.handler.handle_generation("omni", "sample", stream=True)
                    async for part in gen:
                        if "错误:" in part:
                            await gen.aclose()
                            break
                    else:
                        self.fail("Expected a poll failure notice")
                self.assertEqual(self.handler._log_request.await_count, 2)
                self.assertEqual(self.handler._log_request.await_args.args[4], expected)
                self.assertEqual(self.manager.record_error.await_count, int(upstream == "ERROR_RENDER_FAILED"))
        self.manager.record_usage.assert_not_awaited()

    async def test_direct_video_records_one_usage_and_log(self):
        await self._consume("omni", stream=False)
        self.client.generate_video_text.assert_awaited_once()
        self.manager.record_usage.assert_awaited_once_with(17, is_video=True)
        self.manager.record_success.assert_awaited_once_with(17)
        self.handler._log_request.assert_awaited_once()
        self.assertEqual(self.handler._log_request.await_args.args[4], 200)


class TestGenerationHandlerCancellationCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_generation_releases_pending_and_does_not_record_token_error(
        self,
    ):
        started = asyncio.Event()
        logged_rows = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        token = SimpleNamespace(
            id=7,
            email="u@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        async def slow_image_gen(*args, **kwargs):
            started.set()
            await asyncio.sleep(10.0)
            yield "never"

        handler._handle_image_generation = slow_image_gen
        req = FakeDisconnectRequest()

        async def disconnect_once_running():
            await started.wait()
            req.disconnected = True

        with patch.object(routes, "generation_handler", handler), patch.dict(
            os.environ, {"FLOW2API_NON_STREAM_DISCONNECT_CHECK_SECONDS": "0.02"}
        ), patch(
            "src.services.generation_handler.record_generation_result"
        ) as rec_result:
            disc_task = asyncio.create_task(disconnect_once_running())
            try:
                with self.assertRaises(HTTPException) as ctx:
                    await routes._collect_non_stream_result(
                        "gemini-3.1-flash-image-landscape",
                        "cancel in flight",
                        [],
                        raw_request=req,
                    )
                self.assertEqual(ctx.exception.status_code, 499)
            finally:
                await disc_task

        lb.release_pending.assert_awaited_once_with(
            7, for_image_generation=True, for_video_generation=False
        )
        tm.record_error.assert_not_awaited()
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "cancelled"))
        self.assertEqual(len(logged_rows), 1)
        self.assertEqual(logged_rows[0].status_code, 499)
        self.assertEqual(logged_rows[0].status_text, "cancelled")

    async def test_stream_disconnect_between_chunks_releases_pending_via_generator_exit(
        self,
    ):
        logged_rows = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        token = SimpleNamespace(
            id=9,
            email="stream@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-2"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        inner_closed = False

        async def multi_chunk_image_gen(*args, **kwargs):
            nonlocal inner_closed
            try:
                yield handler._create_stream_chunk("progress-1")
                await asyncio.sleep(10.0)
                yield handler._create_stream_chunk("never", finish_reason="stop")
            finally:
                inner_closed = True

        handler._handle_image_generation = multi_chunk_image_gen
        req = FakeDisconnectRequest()

        norm = routes.NormalizedGenerationRequest(
            model="gemini-3.1-flash-image-landscape",
            prompt="stream cancel between chunks",
            images=[],
        )

        with patch.object(routes, "generation_handler", handler), patch(
            "src.services.generation_handler.record_generation_result"
        ) as rec_result:
            received = []
            async for chunk in routes._iterate_openai_stream(
                norm, base_url_override=None, raw_request=req
            ):
                received.append(chunk)
                if "progress-1" in chunk:
                    req.disconnected = True

        self.assertTrue(inner_closed)
        self.assertFalse(any("[DONE]" in c for c in received))
        lb.release_pending.assert_awaited_once_with(
            9, for_image_generation=True, for_video_generation=False
        )
        tm.record_error.assert_not_awaited()
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "cancelled"))
        db.update_request_log.assert_awaited()
        last_update_kwargs = db.update_request_log.await_args_list[-1].kwargs
        self.assertEqual(last_update_kwargs.get("status_code"), 499)
        self.assertEqual(last_update_kwargs.get("status_text"), "cancelled")

    async def test_asgi_spec_2_3_disconnect_during_anext_completes_cleanup_before_return(
        self,
    ):
        started = asyncio.Event()
        inner_closed = asyncio.Event()
        release_completed = asyncio.Event()
        log_499_completed = asyncio.Event()
        cookie_persist_completed = asyncio.Event()
        logged_rows = []
        updates = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        async def fake_update_log(*args, **kwargs):
            # Yield control to verify shielded cleanup survives Starlette's level-triggered CancelScope.
            await asyncio.sleep(0.02)
            updates.append(kwargs)
            if kwargs.get("status_code") == 499:
                log_499_completed.set()

        async def slow_release_pending(*args, **kwargs):
            await asyncio.sleep(0.02)
            release_completed.set()

        async def slow_persist_cookies(*args, **kwargs):
            await asyncio.sleep(0.02)
            cookie_persist_completed.set()

        token = SimpleNamespace(
            id=11,
            email="asgi23-anext@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(side_effect=fake_update_log),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-11"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(side_effect=slow_persist_cookies),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(side_effect=slow_release_pending),
            clear_cooldown_after_success=MagicMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        async def slow_image_gen(*args, **kwargs):
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield handler._create_stream_chunk("never", finish_reason="stop")
            finally:
                inner_closed.set()

        handler._handle_image_generation = slow_image_gen

        body = ChatCompletionRequest(
            model="gemini-3.1-flash-image-landscape",
            messages=[ChatMessage(role="user", content="asgi 2.3 anext disconnect")],
            stream=True,
        )
        req = FakeDisconnectRequest()
        disconnect_trigger = asyncio.Event()
        sent = []

        async def receive():
            await disconnect_trigger.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}

        with patch.object(routes, "generation_handler", handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "15.0",
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "5.0",
            },
        ), patch("src.services.generation_handler.record_generation_result") as rec_result:
            resp = await routes.create_chat_completion(body, req)

            async def trigger():
                await started.wait()
                disconnect_trigger.set()

            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, send)
            finally:
                await trig_task

            # All cleanup must be complete BEFORE resp(...) returns.
            self.assertTrue(inner_closed.is_set())
            self.assertTrue(release_completed.is_set())
            self.assertTrue(log_499_completed.is_set())
            self.assertTrue(cookie_persist_completed.is_set())

        lb.release_pending.assert_awaited_once_with(
            11, for_image_generation=True, for_video_generation=False
        )
        tm.record_error.assert_not_awaited()
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "cancelled"))
        self.assertTrue(any(u.get("status_code") == 499 for u in updates))

    async def test_asgi_spec_2_3_disconnect_during_send_closes_generator_before_return(
        self,
    ):
        inner_closed = asyncio.Event()
        release_completed = asyncio.Event()
        log_499_completed = asyncio.Event()
        send_blocked = asyncio.Event()
        disconnect_trigger = asyncio.Event()
        logged_rows = []
        updates = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        async def fake_update_log(*args, **kwargs):
            await asyncio.sleep(0.02)
            updates.append(kwargs)
            if kwargs.get("status_code") == 499:
                log_499_completed.set()

        async def slow_release_pending(*args, **kwargs):
            await asyncio.sleep(0.02)
            release_completed.set()

        token = SimpleNamespace(
            id=12,
            email="asgi23-send@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(side_effect=fake_update_log),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-12"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(side_effect=slow_release_pending),
            clear_cooldown_after_success=MagicMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        async def chunk_then_wait_image_gen(*args, **kwargs):
            try:
                yield handler._create_stream_chunk("progress-mid-send")
                await asyncio.sleep(10.0)
                yield handler._create_stream_chunk("never", finish_reason="stop")
            finally:
                inner_closed.set()

        handler._handle_image_generation = chunk_then_wait_image_gen

        body = ChatCompletionRequest(
            model="gemini-3.1-flash-image-landscape",
            messages=[ChatMessage(role="user", content="asgi 2.3 send disconnect")],
            stream=True,
        )
        req = FakeDisconnectRequest()

        async def receive():
            await disconnect_trigger.wait()
            return {"type": "http.disconnect"}

        async def blocking_send(message):
            if message["type"] == "http.response.body" and b"progress-mid-send" in message.get(
                "body", b""
            ):
                send_blocked.set()
                await asyncio.sleep(10.0)

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}

        with patch.object(routes, "generation_handler", handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "15.0",
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "5.0",
            },
        ), patch("src.services.generation_handler.record_generation_result") as rec_result:
            resp = await routes.create_chat_completion(body, req)

            async def trigger():
                await send_blocked.wait()
                disconnect_trigger.set()

            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, blocking_send)
            finally:
                await trig_task

            # Even though disconnect hit during `await send(...)`, _ClosingStreamingResponse
            # must close the generator and finish cleanup BEFORE resp(...) returns.
            self.assertTrue(inner_closed.is_set())
            self.assertTrue(release_completed.is_set())
            self.assertTrue(log_499_completed.is_set())

        lb.release_pending.assert_awaited_once_with(
            12, for_image_generation=True, for_video_generation=False
        )
        tm.record_error.assert_not_awaited()
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "cancelled"))
        self.assertTrue(any(u.get("status_code") == 499 for u in updates))

    async def test_stream_disconnect_right_after_terminal_success_chunk_records_200_not_499(
        self,
    ):
        logged_rows = []
        updates = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        async def fake_update_log(*args, **kwargs):
            await asyncio.sleep(0.01)
            updates.append(kwargs)

        token = SimpleNamespace(
            id=13,
            email="terminal-ok@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(side_effect=fake_update_log),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-13"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
            clear_cooldown_after_success=MagicMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        async def succeeding_image_gen(
            token,
            project_id,
            model_config,
            prompt,
            images,
            stream,
            generation_result=None,
            response_state=None,
            **kwargs,
        ):
            if response_state is not None:
                response_state["url"] = "https://example.com/final.png"
            handler._mark_generation_succeeded(generation_result)
            yield handler._create_stream_chunk(
                "![Generated Image](https://example.com/final.png)",
                finish_reason="stop",
            )

        handler._handle_image_generation = succeeding_image_gen
        req = FakeDisconnectRequest()
        norm = routes.NormalizedGenerationRequest(
            model="gemini-3.1-flash-image-landscape",
            prompt="disconnect right after terminal chunk",
            images=[],
        )

        with patch.object(routes, "generation_handler", handler), patch(
            "src.services.generation_handler.record_generation_result"
        ) as rec_result:
            received = []
            async for chunk in routes._iterate_openai_stream(
                norm, base_url_override=None, raw_request=req
            ):
                received.append(chunk)
                if "https://example.com/final.png" in chunk:
                    # Client disconnects immediately after receiving the terminal content chunk.
                    req.disconnected = True

        self.assertTrue(any("final.png" in c for c in received))
        lb.release_pending.assert_awaited_once_with(
            13, for_image_generation=True, for_video_generation=False
        )
        tm.record_usage.assert_awaited_once_with(13, is_video=False)
        tm.record_success.assert_awaited_once_with(13)
        tm.record_error.assert_not_awaited()
        lb.clear_cooldown_after_success.assert_called_once_with(
            13, "image", model=norm.model, lease_token=None
        )
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "success"))
        self.assertTrue(updates)
        self.assertEqual(updates[-1].get("status_code"), 200)
        self.assertEqual(updates[-1].get("status_text"), "completed")
        self.assertEqual(updates[-1].get("progress"), 100)

    async def test_disconnect_during_select_token_finalizes_started_102_log_with_499(self):
        select_started = asyncio.Event()
        logged_rows = []
        updates = []

        async def fake_add_log(log):
            logged_rows.append(log)
            return len(logged_rows)

        async def fake_update_log(*args, **kwargs):
            await asyncio.sleep(0.01)
            updates.append(kwargs)

        async def slow_select_token(*args, **kwargs):
            select_started.set()
            await asyncio.sleep(10.0)
            return None

        db = SimpleNamespace(
            add_request_log=AsyncMock(side_effect=fake_add_log),
            update_request_log=AsyncMock(side_effect=fake_update_log),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(),
            ensure_project_exists=AsyncMock(),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(side_effect=slow_select_token),
            release_pending=AsyncMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        body = ChatCompletionRequest(
            model="gemini-3.1-flash-image-landscape",
            messages=[ChatMessage(role="user", content="disconnect during select_token")],
            stream=True,
        )
        req = FakeDisconnectRequest()
        disconnect_trigger = asyncio.Event()

        async def receive():
            await disconnect_trigger.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}

        with patch.object(routes, "generation_handler", handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "15.0",
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "5.0",
            },
        ), patch("src.services.generation_handler.record_generation_result") as rec_result:
            resp = await routes.create_chat_completion(body, req)

            async def trigger():
                await select_started.wait()
                disconnect_trigger.set()

            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, send)
            finally:
                await trig_task

        self.assertEqual(len(logged_rows), 1)
        self.assertEqual(logged_rows[0].status_code, 102)
        self.assertTrue(updates)
        self.assertEqual(updates[-1].get("status_code"), 499)
        self.assertEqual(updates[-1].get("status_text"), "cancelled")
        lb.release_pending.assert_not_awaited()
        rec_result.assert_called_once()
        self.assertEqual(rec_result.call_args.args[:2], ("image", "cancelled"))

    async def test_gemini_asgi_spec_2_3_disconnect_during_send_closes_generator_before_return(
        self,
    ):
        inner_closed = asyncio.Event()
        release_completed = asyncio.Event()
        send_blocked = asyncio.Event()
        disconnect_trigger = asyncio.Event()

        async def slow_release_pending(*args, **kwargs):
            await asyncio.sleep(0.02)
            release_completed.set()

        token = SimpleNamespace(
            id=14,
            email="gemini-asgi23@example.com",
            at="at-token",
            user_paygate_tier="PAYGATE_TIER_ONE",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(return_value=1),
            update_request_log=AsyncMock(),
        )
        tm = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-14"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            persist_rotated_cookies=AsyncMock(),
        )
        lb = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(side_effect=slow_release_pending),
            clear_cooldown_after_success=MagicMock(),
        )
        fc = SimpleNamespace(
            clear_request_fingerprint=MagicMock(),
            prefill_remote_browser_pool=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=fc,
            token_manager=tm,
            load_balancer=lb,
            db=db,
            concurrency_manager=SimpleNamespace(),
            proxy_manager=SimpleNamespace(),
        )

        async def chunk_then_wait_image_gen(*args, **kwargs):
            try:
                yield handler._create_stream_chunk("gemini-progress-mid-send")
                await asyncio.sleep(10.0)
            finally:
                inner_closed.set()

        handler._handle_image_generation = chunk_then_wait_image_gen

        gem_req = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="gemini send")])]
        )
        req = FakeDisconnectRequest()

        async def receive():
            await disconnect_trigger.wait()
            return {"type": "http.disconnect"}

        async def blocking_send(message):
            if message["type"] == "http.response.body" and b"gemini-progress-mid-send" in message.get(
                "body", b""
            ):
                send_blocked.set()
                await asyncio.sleep(10.0)

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}

        with patch.object(routes, "generation_handler", handler), patch.dict(
            os.environ,
            {
                "FLOW2API_SSE_KEEPALIVE_SECONDS": "15.0",
                "FLOW2API_DISCONNECT_CHECK_SECONDS": "5.0",
            },
        ):
            resp = await routes.stream_generate_content(
                "gemini-3.1-flash-image-landscape", gem_req, req
            )

            async def trigger():
                await send_blocked.wait()
                disconnect_trigger.set()

            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, blocking_send)
            finally:
                await trig_task

            self.assertTrue(inner_closed.is_set())
            self.assertTrue(release_completed.is_set())

        lb.release_pending.assert_awaited_once_with(
            14, for_image_generation=True, for_video_generation=False
        )


if __name__ == "__main__":
    unittest.main()
