"""Unit tests for graceful drain mode (DrainManager, admin API, and generation routes)."""

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api import admin as admin_api
from src.api import routes as api_routes
from src.core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
)
from src.services.drain_manager import (
    DrainManager,
    GenerationDrainingError,
)


def _fake_request():
    return types.SimpleNamespace(
        headers={"host": "flow.example.internal"},
        url=types.SimpleNamespace(scheme="https", netloc="flow.example.internal"),
    )


class _ManualClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DrainManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_enable_disable_clamping_and_ttl_auto_expiry(self):
        mono = _ManualClock(500.0)
        wall = _ManualClock(1_700_000_000.0)
        mgr = DrainManager(clock=mono, wall_clock=wall)

        initial = mgr.get_status()
        self.assertFalse(initial["enabled"])
        self.assertIsNone(initial["reason"])
        self.assertEqual(initial["retry_after_seconds"], 5)
        self.assertEqual(initial["in_flight"], 0)
        self.assertTrue(initial["drained"])
        self.assertEqual(initial["rejected_count"], 0)
        self.assertIsNone(initial["enabled_at"])
        self.assertIsNone(initial["expires_at"])
        self.assertIsNone(initial["remaining_ttl_seconds"])

        # Out-of-bounds retry_after_seconds clamps to [1, 300]; ttl_seconds clamps to >= 1.
        clamped_high = mgr.set_draining(
            True,
            reason="  release v1.2  ",
            retry_after_seconds=999,
            ttl_seconds=60,
        )
        self.assertTrue(clamped_high["enabled"])
        self.assertEqual(clamped_high["reason"], "release v1.2")
        self.assertEqual(clamped_high["retry_after_seconds"], 300)
        self.assertEqual(clamped_high["ttl_seconds"], 60)
        self.assertEqual(clamped_high["enabled_at"], 1_700_000_000.0)
        self.assertEqual(clamped_high["expires_at"], 1_700_000_060.0)
        self.assertEqual(clamped_high["remaining_ttl_seconds"], 60.0)

        clamped_low = mgr.set_draining(
            True,
            reason="",
            retry_after_seconds=0,
            ttl_seconds=0,
        )
        self.assertIsNone(clamped_low["reason"])
        self.assertEqual(clamped_low["retry_after_seconds"], 1)
        self.assertEqual(clamped_low["ttl_seconds"], 1)

        # Advance past TTL -> auto-expires without manual disable.
        mono.advance(1.5)
        self.assertFalse(mgr.is_draining())
        expired = mgr.get_status()
        self.assertFalse(expired["enabled"])
        self.assertIsNone(expired["reason"])
        self.assertIsNone(expired["enabled_at"])
        self.assertIsNone(expired["expires_at"])
        self.assertIsNone(expired["remaining_ttl_seconds"])
        mgr.ensure_not_draining()

    async def test_track_request_releases_on_exception_and_cancellation(self):
        mgr = DrainManager()

        with self.assertRaises(ValueError):
            async with mgr.track_request():
                self.assertEqual(mgr.in_flight, 1)
                self.assertFalse(mgr.get_status()["drained"])
                raise ValueError("boom")

        self.assertEqual(mgr.in_flight, 0)
        self.assertTrue(mgr.get_status()["drained"])

        started = asyncio.Event()

        async def cancellable():
            async with mgr.track_request():
                started.set()
                await asyncio.Future()

        task = asyncio.create_task(cancellable())
        await started.wait()
        self.assertEqual(mgr.in_flight, 1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(mgr.in_flight, 0)
        self.assertTrue(mgr.get_status()["drained"])

    async def test_in_flight_finishes_while_new_requests_rejected(self):
        mgr = DrainManager()
        started = asyncio.Event()
        release = asyncio.Event()

        async def worker():
            async with mgr.track_request():
                started.set()
                await release.wait()
                return "done"

        task = asyncio.create_task(worker())
        await started.wait()

        status = mgr.set_draining(True, reason="deploy", retry_after_seconds=9)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["in_flight"], 1)
        self.assertFalse(status["drained"])

        with self.assertRaises(GenerationDrainingError) as ctx:
            async with mgr.track_request():
                pass
        self.assertEqual(ctx.exception.retry_after_seconds, 9)
        self.assertIn("deploy", str(ctx.exception))
        self.assertEqual(mgr.get_status()["rejected_count"], 1)

        release.set()
        self.assertEqual(await task, "done")
        after = mgr.get_status()
        self.assertEqual(after["in_flight"], 0)
        self.assertTrue(after["drained"])


class AdminDrainApiTests(unittest.IsolatedAsyncioTestCase):
    def test_admin_drain_routes_require_admin_auth(self):
        found = {}
        for route in admin_api.router.routes:
            if getattr(route, "path", None) == "/api/admin/drain":
                dep_calls = [dep.call for dep in route.dependant.dependencies]
                for method in getattr(route, "methods", set()):
                    found[method] = dep_calls

        self.assertIn("GET", found)
        self.assertIn("POST", found)
        self.assertIn(admin_api.verify_admin_token, found["GET"])
        self.assertIn(admin_api.verify_admin_token, found["POST"])

    async def test_admin_drain_enable_status_disable_and_ttl_expiry(self):
        mono = _ManualClock(100.0)
        wall = _ManualClock(1_700_000_000.0)
        mgr = DrainManager(clock=mono, wall_clock=wall)

        with patch.object(admin_api, "drain_manager", mgr):
            initial = await admin_api.get_drain_status(token="admin-tok")
            self.assertTrue(initial["success"])
            self.assertFalse(initial["drain"]["enabled"])
            self.assertTrue(initial["drain"]["drained"])

            enabled = await admin_api.set_drain_mode(
                admin_api.DrainModeRequest(
                    enabled=True,
                    reason="rolling restart",
                    retry_after_seconds=12,
                    ttl_seconds=30,
                ),
                token="admin-tok",
            )
            self.assertTrue(enabled["success"])
            self.assertTrue(enabled["drain"]["enabled"])
            self.assertEqual(enabled["drain"]["reason"], "rolling restart")
            self.assertEqual(enabled["drain"]["retry_after_seconds"], 12)
            self.assertEqual(enabled["drain"]["remaining_ttl_seconds"], 30.0)

            mono.advance(10.0)
            mid = await admin_api.get_drain_status(token="admin-tok")
            self.assertTrue(mid["drain"]["enabled"])
            self.assertEqual(mid["drain"]["remaining_ttl_seconds"], 20.0)

            disabled = await admin_api.set_drain_mode(
                admin_api.DrainModeRequest(enabled=False),
                token="admin-tok",
            )
            self.assertTrue(disabled["success"])
            self.assertFalse(disabled["drain"]["enabled"])
            self.assertIsNone(disabled["drain"]["remaining_ttl_seconds"])

            # Re-enable and verify TTL auto-expiry through GET endpoint.
            await admin_api.set_drain_mode(
                admin_api.DrainModeRequest(enabled=True, reason="ttl-test", ttl_seconds=15),
                token="admin-tok",
            )
            mono.advance(16.0)
            after_expiry = await admin_api.get_drain_status(token="admin-tok")
            self.assertTrue(after_expiry["success"])
            self.assertFalse(after_expiry["drain"]["enabled"])
            self.assertIsNone(after_expiry["drain"]["reason"])


class RouteDrainModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_openai_and_gemini_while_models_stays_200(self):
        mgr = DrainManager()
        mgr.set_draining(True, reason="deploy-sha", retry_after_seconds=7)

        mock_handler = MagicMock()
        mock_handler.handle_generation = MagicMock(
            side_effect=AssertionError("handler must not be invoked while draining")
        )

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            # OpenAI non-stream -> 503 + Retry-After + OpenAI error shape
            resp_openai = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="hello")],
                    stream=False,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(resp_openai.status_code, 503)
            self.assertEqual(resp_openai.headers.get("retry-after"), "7")
            openai_body = json.loads(resp_openai.body.decode("utf-8"))
            self.assertEqual(openai_body["error"]["type"], "service_unavailable")
            self.assertEqual(openai_body["error"]["code"], "server_draining")
            self.assertIn("deploy-sha", openai_body["error"]["message"])

            # OpenAI stream -> 503 JSON before opening SSE stream
            resp_openai_stream = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="hello")],
                    stream=True,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(resp_openai_stream.status_code, 503)
            self.assertEqual(resp_openai_stream.headers.get("retry-after"), "7")

            # Gemini generateContent -> 503 + Retry-After + Gemini error shape
            resp_gemini = await api_routes.generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "a cat"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(resp_gemini.status_code, 503)
            self.assertEqual(resp_gemini.headers.get("retry-after"), "7")
            gemini_body = json.loads(resp_gemini.body.decode("utf-8"))
            self.assertEqual(gemini_body["error"]["code"], 503)
            self.assertEqual(gemini_body["error"]["status"], "UNAVAILABLE")
            self.assertIn("deploy-sha", gemini_body["error"]["message"])

            # Gemini streamGenerateContent -> 503 + Retry-After + Gemini error shape
            resp_gemini_stream = await api_routes.stream_generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "a cat"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(resp_gemini_stream.status_code, 503)
            self.assertEqual(resp_gemini_stream.headers.get("retry-after"), "7")

            # Model listing endpoints remain HTTP 200 while draining.
            models_resp = await api_routes.list_models(api_key="test-key")
            self.assertEqual(models_resp.status_code, 200)
            gemini_models_resp = await api_routes.list_gemini_models(api_key="test-key")
            self.assertEqual(gemini_models_resp.status_code, 200)

        status = mgr.get_status()
        self.assertEqual(status["rejected_count"], 4)
        self.assertEqual(status["in_flight"], 0)
        self.assertTrue(status["drained"])

    async def test_non_stream_in_flight_finishes_while_concurrent_gets_503(self):
        mgr = DrainManager()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_handle_generation(**kwargs):
            started.set()
            await release.wait()
            yield json.dumps(
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "done"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )

        mock_handler = types.SimpleNamespace(handle_generation=slow_handle_generation)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            in_flight_task = asyncio.create_task(
                api_routes.create_chat_completion(
                    ChatCompletionRequest(
                        model="gemini-3.1-flash-image-landscape",
                        messages=[ChatMessage(role="user", content="first")],
                        stream=False,
                    ),
                    raw_request=_fake_request(),
                    api_key="test-key",
                )
            )
            await started.wait()

            # Enable drain while the first request is in flight.
            mid = mgr.set_draining(True, reason="deploy", retry_after_seconds=6)
            self.assertEqual(mid["in_flight"], 1)
            self.assertFalse(mid["drained"])

            # Concurrent new request gets 503 immediately.
            rejected = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="second")],
                    stream=False,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers.get("retry-after"), "6")

            # Release the in-flight request -> completes cleanly and drained becomes True.
            release.set()
            ok_resp = await in_flight_task
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(
                json.loads(ok_resp.body.decode("utf-8"))["choices"][0]["message"]["content"],
                "done",
            )

            after = mgr.get_status()
            self.assertEqual(after["in_flight"], 0)
            self.assertTrue(after["drained"])
            self.assertEqual(after["rejected_count"], 1)

    async def test_openai_streaming_keeps_in_flight_until_stream_finishes(self):
        mgr = DrainManager()
        chunk_sent = asyncio.Event()
        release = asyncio.Event()

        async def slow_stream(**kwargs):
            yield 'data: {"choices":[{"index":0,"delta":{"content":"part1"},"finish_reason":null}]}\n\n'
            chunk_sent.set()
            await release.wait()
            yield 'data: {"choices":[{"index":0,"delta":{"content":"part2"},"finish_reason":"stop"}]}\n\n'

        mock_handler = types.SimpleNamespace(handle_generation=slow_stream)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            resp = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="stream me")],
                    stream=True,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            # Even right after returning StreamingResponse, in_flight must remain 1.
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            self.assertFalse(mgr.get_status()["drained"])

            chunks = []

            async def consume():
                async for item in resp.body_iterator:
                    chunks.append(item)

            consumer = asyncio.create_task(consume())
            await chunk_sent.wait()

            # Enable drain mid-stream.
            mgr.set_draining(True, reason="upgrade", retry_after_seconds=8)
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            self.assertFalse(mgr.get_status()["drained"])

            # New Gemini request during active OpenAI stream is rejected with 503.
            rejected = await api_routes.generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "blocked"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers.get("retry-after"), "8")

            # Finish stream -> in_flight drops to 0 and drained becomes True.
            release.set()
            await consumer
            self.assertTrue(any("part1" in c for c in chunks))
            self.assertTrue(any("part2" in c for c in chunks))
            self.assertEqual(chunks[-1], "data: [DONE]\n\n")

            after = mgr.get_status()
            self.assertEqual(after["in_flight"], 0)
            self.assertTrue(after["drained"])
            self.assertEqual(after["rejected_count"], 1)

    async def test_gemini_streaming_tracks_in_flight_and_cleans_up_on_early_close(self):
        mgr = DrainManager()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_stream(**kwargs):
            started.set()
            yield 'data: {"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
            await release.wait()
            yield 'data: {"choices":[{"index":0,"delta":{"content":"world"},"finish_reason":"stop"}]}\n\n'

        mock_handler = types.SimpleNamespace(handle_generation=slow_stream)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            # Case 1: Close stream before iterating at all -> must still release in_flight.
            unstarted = await api_routes.stream_generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "abort early"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            await unstarted.body_iterator.aclose()
            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])

            # Case 2: Consume first event, enable drain, then close mid-stream.
            resp = await api_routes.stream_generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "partial"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            first_event = await resp.body_iterator.__anext__()
            await started.wait()
            self.assertIn("hello", first_event)

            mgr.set_draining(True, reason="deploy", retry_after_seconds=5)
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            self.assertFalse(mgr.get_status()["drained"])

            await resp.body_iterator.aclose()
            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])

    async def test_streaming_asgi_send_error_still_releases_in_flight(self):
        mgr = DrainManager()

        async def two_chunk_stream(**kwargs):
            yield 'data: {"choices":[{"index":0,"delta":{"content":"part1"},"finish_reason":null}]}\n\n'
            yield 'data: {"choices":[{"index":0,"delta":{"content":"part2"},"finish_reason":"stop"}]}\n\n'

        mock_handler = types.SimpleNamespace(handle_generation=two_chunk_stream)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            resp = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="disconnect mid send")],
                    stream=True,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(mgr.get_status()["in_flight"], 1)

            sent_messages = []

            async def failing_send(message):
                sent_messages.append(message)
                if message["type"] == "http.response.body":
                    raise OSError("client disconnected")

            async def receive():
                await asyncio.Future()

            scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
            with self.assertRaises(Exception):
                await resp(scope, receive, failing_send)

            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])


if __name__ == "__main__":
    unittest.main()
