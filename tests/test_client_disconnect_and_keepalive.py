import asyncio
import contextvars
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from src.api import routes
from src.core.models import (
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

        async def slow_gen():
            nonlocal closed
            try:
                await asyncio.sleep(0.08)
                yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            finally:
                closed = True

        req = FakeDisconnectRequest()
        items = []
        with patch.dict(os.environ, {"FLOW2API_SSE_KEEPALIVE_SECONDS": "0.02"}):
            async for is_keepalive, chunk in routes._iter_with_keepalive(
                slow_gen(), raw_request=req
            ):
                items.append((is_keepalive, chunk))

        keepalives = [chunk for is_ka, chunk in items if is_ka]
        payloads = [chunk for is_ka, chunk in items if not is_ka]
        self.assertGreaterEqual(len(keepalives), 2)
        self.assertTrue(all(k == ": keepalive\n\n" for k in keepalives))
        self.assertEqual(
            payloads, ['data: {"choices":[{"delta":{"content":"hello"}}]}\n\n']
        )
        self.assertTrue(closed)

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


if __name__ == "__main__":
    unittest.main()
