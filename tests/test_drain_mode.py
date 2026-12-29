"""Unit tests for graceful drain mode (DrainManager, admin API, and generation routes)."""

import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI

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

        status = mgr.set_draining(True, reason="private-note", retry_after_seconds=9)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["in_flight"], 1)
        self.assertFalse(status["drained"])

        with self.assertRaises(GenerationDrainingError) as ctx:
            async with mgr.track_request():
                pass
        self.assertEqual(ctx.exception.retry_after_seconds, 9)
        self.assertNotIn("private-note", str(ctx.exception))
        self.assertIn("9s", str(ctx.exception))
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

    async def test_admin_drain_accepts_null_retry_after_and_ttl_defaults(self):
        mono = _ManualClock(200.0)
        wall = _ManualClock(1_700_000_000.0)
        mgr = DrainManager(clock=mono, wall_clock=wall)

        payload = admin_api.DrainModeRequest.model_validate(
            {
                "enabled": True,
                "reason": "null defaults",
                "retry_after_seconds": None,
                "ttl_seconds": None,
            }
        )
        self.assertIsNone(payload.retry_after_seconds)
        self.assertIsNone(payload.ttl_seconds)

        with patch.object(admin_api, "drain_manager", mgr):
            enabled = await admin_api.set_drain_mode(payload, token="admin-tok")
            self.assertTrue(enabled["success"])
            self.assertTrue(enabled["drain"]["enabled"])
            self.assertEqual(enabled["drain"]["retry_after_seconds"], 5)
            self.assertEqual(enabled["drain"]["ttl_seconds"], 600)
            self.assertEqual(enabled["drain"]["remaining_ttl_seconds"], 600.0)


class RouteDrainModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_asgi_tracks_responses_until_final_body_send_finishes(self):
        app = FastAPI()
        app.include_router(api_routes.router)
        app.dependency_overrides[api_routes.verify_api_key_flexible] = lambda: "test-key"

        async def generate(**kwargs):
            yield json.dumps({"choices": [{"message": {"content": "done"}}]})

        tokens = AsyncMock()
        tokens.get_token.return_value = types.SimpleNamespace(is_active=True)
        tokens.resolve_or_create_project.return_value = ("p", "project", True)
        handler = types.SimpleNamespace(token_manager=tokens, handle_generation=generate)
        chat = {"model": "omni", "messages": [{"role": "user", "content": "hello"}]}
        gemini = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        invalid = {**chat, "messages": [{"role": "user", "content": ""}]}
        for path, payload, version, expected_status in (
            ("/v1/chat/completions", {**chat, "stream": False}, "2.4", 200),
            ("/v1/chat/completions", invalid, "2.4", 400),
            ("/v1beta/models/omni:generateContent", gemini, "2.4", 200),
            ("/v1/flow/projects", {"name": "project", "token_id": 1}, "2.4", 200),
            ("/v1/chat/completions", {**chat, "stream": True}, "2.3", 200),
            ("/v1/chat/completions", {**chat, "stream": True}, "2.4", 200),
        ):
            outcomes = ("success",) if payload.get("stream") else ("success", "failure", "cancel")
            for outcome in outcomes:
                with self.subTest(path=path, version=version, outcome=outcome):
                    mgr = DrainManager()
                    with (
                        patch.object(api_routes, "generation_handler", handler),
                        patch.object(api_routes, "drain_manager", mgr),
                    ):
                        await self._check_body_send(
                            app, path, payload, version, outcome, mgr, expected_status
                        )

    async def _check_body_send(self, app, path, payload, version, outcome, mgr, expected_status):
        scope = {
            "type": "http", "method": "POST", "path": path, "query_string": b"",
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
            "asgi": {"version": "3.0", "spec_version": version},
        }
        body = json.dumps(payload).encode()
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def receive():
            nonlocal body
            if body is None:
                await asyncio.Event().wait()
            data, body = body, None
            return {"type": "http.request", "body": data}

        async def send(message):
            if message["type"] == "http.response.start":
                self.assertEqual(message["status"], expected_status)
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                blocked.set()
                await release.wait()
                if outcome == "failure":
                    raise OSError("send failed")

        task = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            status = mgr.set_draining(True)
        finally:
            if outcome == "cancel":
                task.cancel()
            release.set()
            if outcome == "success":
                await task
            else:
                with self.assertRaises(OSError if outcome == "failure" else asyncio.CancelledError):
                    await task
        self.assertEqual(status["in_flight"], 1)
        self.assertFalse(status["drained"])
        self.assertEqual(mgr.in_flight, 0)

    async def test_svg_project_selection_and_creation_during_drain(self):
        mgr = DrainManager()
        mgr.set_draining(True, retry_after_seconds=12)
        handler = AsyncMock()
        token = types.SimpleNamespace(id=7, at="at")
        handler.load_balancer.select_token.return_value = token
        tokens = handler.token_manager
        tokens.ensure_valid_token.return_value = token
        tokens.find_generation_project.return_value = types.SimpleNamespace(token_id=7)
        client = handler.flow_client
        client.lookup_media_origin.return_value = {"token_id": 7, "project_id": "origin"}
        client.get_svg_layers.return_value = {"layers": []}

        async def create(token_id):
            self.assertEqual(mgr.in_flight, 1)
            return "new"

        tokens.ensure_project_exists.side_effect = create
        with (
            patch.object(api_routes, "generation_handler", handler),
            patch.object(api_routes, "drain_manager", mgr),
        ):
            await api_routes.flow_get_svg("svg", api_key="test-key")
            self.assertEqual(client.get_svg_layers.await_args.args[1], "origin")
            tokens.list_token_projects.assert_not_awaited()
            client.lookup_media_origin.return_value = None
            tokens.list_token_projects.return_value = [
                {"project_id": "first", "is_current": False},
                {"project_id": "existing", "is_current": True},
            ]
            await api_routes.flow_get_svg("svg", api_key="test-key")
            tokens.list_token_projects.assert_awaited_once_with(token_id=7)
            self.assertEqual(client.get_svg_layers.await_args.args[1], "existing")
            tokens.list_token_projects.return_value = []
            rejected = await api_routes.flow_get_svg("svg", api_key="test-key")
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers["retry-after"], "12")
            tokens.ensure_project_exists.assert_not_awaited()
            self.assertEqual(client.get_svg_layers.await_count, 2)
            mgr.set_draining(False)
            tokens.list_token_projects.reset_mock()
            await api_routes.flow_get_svg("svg", api_key="test-key")
            tokens.list_token_projects.assert_not_awaited()
            tokens.ensure_project_exists.assert_awaited_once_with(7)
            self.assertEqual(client.get_svg_layers.await_args.args[1], "new")
            self.assertEqual(mgr.in_flight, 0)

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
            self.assertNotIn("deploy-sha", openai_body["error"]["message"])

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
            self.assertNotIn("deploy-sha", gemini_body["error"]["message"])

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

    async def test_cancel_waits_for_slow_stream_cleanup(self):
        await self._check_slow_cleanup(close_pending=False)

    async def test_close_waits_for_pending_read_cleanup(self):
        await self._check_slow_cleanup(close_pending=True)

    async def _check_slow_cleanup(self, *, close_pending):
        mgr = DrainManager()
        started = asyncio.Event()
        cleaning = asyncio.Event()
        finish = asyncio.Event()

        async def stream(**kwargs):
            try:
                started.set()
                await asyncio.Event().wait()
                yield "unreachable"
            finally:
                cleaning.set()
                await finish.wait()

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", types.SimpleNamespace(handle_generation=stream)),
        ):
            resp = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="hello")],
                    stream=True,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            pending = asyncio.create_task(resp.body_iterator.__anext__())
            await asyncio.wait_for(started.wait(), 1)
            mgr.set_draining(True)
            if close_pending:
                closing = asyncio.create_task(resp.body_iterator.aclose())
            else:
                pending.cancel()
                closing = pending
            try:
                await asyncio.wait_for(cleaning.wait(), 1)
                await asyncio.wait({closing}, timeout=0.05)
                self.assertFalse(mgr.get_status()["drained"])
                self.assertEqual(mgr.in_flight, 1)
                self.assertFalse(closing.done())
                self.assertFalse(pending.done())
            finally:
                finish.set()
                if not cleaning.is_set():
                    pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                if close_pending:
                    await closing
            self.assertTrue(mgr.get_status()["drained"])

    async def test_project_creation_tracked_and_rejected_while_listing_allowed(self):
        mgr = DrainManager()

        async def create(*args, **kwargs):
            self.assertEqual(mgr.in_flight, 1)
            mgr.set_draining(True, retry_after_seconds=13)
            return "p", "project", True

        tokens = AsyncMock()
        tokens.get_token.return_value = types.SimpleNamespace(is_active=True)
        tokens.resolve_or_create_project.side_effect = create
        tokens.list_token_projects.return_value = []
        request = api_routes.FlowProjectCreateRequest(name="project", token_id=1)
        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", types.SimpleNamespace(token_manager=tokens)),
        ):
            result = await api_routes.create_flow_project(request, api_key="test-key")
            self.assertTrue(result["created"])
            self.assertEqual(mgr.in_flight, 0)
            rejected = await api_routes.create_flow_project(request, api_key="test-key")
            self.assertEqual(rejected.status_code, 503)
            self.assertEqual(rejected.headers["retry-after"], "13")
            tokens.get_token.assert_awaited_once_with(1)
            listing = await api_routes.list_flow_projects(token_id=1, api_key="test-key")
            self.assertEqual(listing["count"], 0)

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

    async def test_streaming_asgi_spec_2_3_disconnect_finishes_inner_cleanup_before_drained(
        self,
    ):
        mgr = DrainManager()
        started = asyncio.Event()
        disconnect_trigger = asyncio.Event()
        inner_cleanup_done = False
        in_flight_during_inner_cleanup = None
        drained_during_inner_cleanup = None

        async def hanging_stream(**kwargs):
            nonlocal inner_cleanup_done
            nonlocal in_flight_during_inner_cleanup
            nonlocal drained_during_inner_cleanup
            started.set()
            try:
                await asyncio.sleep(10.0)
                yield 'data: {"choices":[{"index":0,"delta":{"content":"never"},"finish_reason":"stop"}]}\n\n'
            finally:
                # Real async suspension point inside Starlette 0.48's cancelled CancelScope.
                await asyncio.sleep(0.03)
                snapshot = mgr.get_status()
                in_flight_during_inner_cleanup = snapshot["in_flight"]
                drained_during_inner_cleanup = snapshot["drained"]
                inner_cleanup_done = True

        mock_handler = types.SimpleNamespace(handle_generation=hanging_stream)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            resp = await api_routes.create_chat_completion(
                ChatCompletionRequest(
                    model="gemini-3.1-flash-image-landscape",
                    messages=[ChatMessage(role="user", content="asgi 2.3 disconnect")],
                    stream=True,
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            mgr.set_draining(True, reason="deploy-2.3", retry_after_seconds=5)

            async def receive():
                await disconnect_trigger.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                pass

            async def trigger():
                await started.wait()
                disconnect_trigger.set()

            scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, send)
            finally:
                await trig_task

            self.assertTrue(inner_cleanup_done)
            # Inner async cleanup must complete while in_flight is still 1 / drained is False.
            self.assertEqual(in_flight_during_inner_cleanup, 1)
            self.assertFalse(drained_during_inner_cleanup)
            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])

    async def test_streaming_asgi_spec_2_3_disconnect_during_send_finishes_inner_cleanup_before_drained(
        self,
    ):
        mgr = DrainManager()
        send_blocked = asyncio.Event()
        disconnect_trigger = asyncio.Event()
        inner_cleanup_done = False
        in_flight_during_inner_cleanup = None

        async def chunk_then_wait_stream(**kwargs):
            nonlocal inner_cleanup_done, in_flight_during_inner_cleanup
            try:
                yield 'data: {"choices":[{"index":0,"delta":{"content":"first"},"finish_reason":null}]}\n\n'
                await asyncio.sleep(10.0)
            finally:
                await asyncio.sleep(0.03)
                in_flight_during_inner_cleanup = mgr.get_status()["in_flight"]
                inner_cleanup_done = True

        mock_handler = types.SimpleNamespace(handle_generation=chunk_then_wait_stream)

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            resp = await api_routes.stream_generate_content(
                model="gemini-3.1-flash-image-landscape",
                request=GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[{"text": "send block"}])]
                ),
                raw_request=_fake_request(),
                api_key="test-key",
            )
            mgr.set_draining(True, reason="deploy-send", retry_after_seconds=5)

            async def receive():
                await disconnect_trigger.wait()
                return {"type": "http.disconnect"}

            async def blocking_send(message):
                if message["type"] == "http.response.body" and b"first" in message.get(
                    "body", b""
                ):
                    send_blocked.set()
                    await asyncio.sleep(10.0)

            async def trigger():
                await send_blocked.wait()
                disconnect_trigger.set()

            scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
            trig_task = asyncio.create_task(trigger())
            try:
                await resp(scope, receive, blocking_send)
            finally:
                await trig_task

            self.assertTrue(inner_cleanup_done)
            self.assertEqual(in_flight_during_inner_cleanup, 1)
            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])

    async def test_flow_media_tool_mutations_reject_during_drain_while_read_stays_accessible(
        self,
    ):
        mgr = DrainManager()
        mgr.set_draining(True, reason="private-note", retry_after_seconds=11)

        token = types.SimpleNamespace(
            id=1,
            at="at-tok",
            user_paygate_tier="PAYGATE_TIER_ONE",
            google_cookies=None,
        )
        flow_client = types.SimpleNamespace(
            segment_image=MagicMock(
                side_effect=AssertionError("segment_image must not run while draining")
            ),
            decompose_image_layers=MagicMock(
                side_effect=AssertionError("decompose_image_layers must not run while draining")
            ),
            generate_svg_layers=MagicMock(
                side_effect=AssertionError("generate_svg_layers must not run while draining")
            ),
            crop_image=MagicMock(
                side_effect=AssertionError("crop_image must not run while draining")
            ),
            upsample_image=MagicMock(
                side_effect=AssertionError("upsample_image must not run while draining")
            ),
            get_svg_layers=MagicMock(
                side_effect=lambda *args, **kwargs: asyncio.sleep(
                    0, result={"mediaId": "svg-123", "layers": []}
                )
            ),
        )
        load_balancer = types.SimpleNamespace(
            select_token=MagicMock(side_effect=lambda **kwargs: asyncio.sleep(0, result=token)),
        )
        token_manager = types.SimpleNamespace(
            ensure_valid_token=MagicMock(side_effect=lambda t: asyncio.sleep(0, result=t)),
            list_token_projects=AsyncMock(return_value=[{"project_id": "proj-1"}]),
        )
        mock_handler = types.SimpleNamespace(
            flow_client=flow_client,
            load_balancer=load_balancer,
            token_manager=token_manager,
            _log_request=MagicMock(side_effect=lambda **kwargs: asyncio.sleep(0)),
        )
        fake_http_request = types.SimpleNamespace(
            headers={},
            url=types.SimpleNamespace(scheme="http", netloc="testserver"),
        )

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            seg_resp = await api_routes.flow_segment_image(
                api_routes.FlowMediaToolRequest(mediaId="m-1"),
                fake_http_request,
                api_key="test-key",
            )
            layers_resp = await api_routes.flow_decompose_image_layers(
                api_routes.FlowMediaToolRequest(mediaId="m-1"),
                fake_http_request,
                api_key="test-key",
            )
            svg_resp = await api_routes.flow_generate_svg(
                api_routes.FlowSvgGenerateRequest(prompt="a star"),
                fake_http_request,
                api_key="test-key",
            )
            crop_resp = await api_routes.flow_crop_image(
                api_routes.FlowCropRequest(
                    mediaId="m-1", top=0.0, left=0.0, bottom=0.5, right=0.5
                ),
                api_key="test-key",
            )
            upsample_resp = await api_routes.flow_upsample_image(
                api_routes.FlowUpsampleRequest(mediaId="m-1", resolution="2k"),
                api_key="test-key",
            )

            for resp in (seg_resp, layers_resp, svg_resp, crop_resp, upsample_resp):
                self.assertEqual(resp.status_code, 503)
                self.assertEqual(resp.headers.get("retry-after"), "11")
                body = json.loads(resp.body.decode("utf-8"))
                self.assertEqual(body["error"]["code"], "server_draining")
                self.assertNotIn("private-note", body["error"]["message"])

            # Read-only GET /v1/flow/images/svg/{media_id} remains accessible during drain.
            get_svg_result = await api_routes.flow_get_svg(
                media_id="svg-123",
                api_key="test-key",
            )
            self.assertEqual(get_svg_result, {"mediaId": "svg-123", "layers": []})

        status = mgr.get_status()
        self.assertEqual(status["rejected_count"], 5)
        self.assertEqual(status["in_flight"], 0)
        self.assertTrue(status["drained"])

    async def test_flow_media_tool_tracks_in_flight_until_completion(self):
        mgr = DrainManager()
        started = asyncio.Event()
        release = asyncio.Event()
        token = types.SimpleNamespace(
            id=2,
            at="at-tok",
            user_paygate_tier="PAYGATE_TIER_ONE",
            google_cookies=None,
        )

        async def slow_segment(*args, **kwargs):
            started.set()
            await release.wait()
            return {"segments": [{"id": 1}]}

        mock_handler = types.SimpleNamespace(
            flow_client=types.SimpleNamespace(segment_image=slow_segment),
            load_balancer=types.SimpleNamespace(
                is_token_quota_exhausted=MagicMock(return_value=False),
                select_token=MagicMock(
                    side_effect=lambda **kwargs: asyncio.sleep(0, result=token)
                ),
            ),
            token_manager=types.SimpleNamespace(
                ensure_valid_token=MagicMock(
                    side_effect=lambda t: asyncio.sleep(0, result=t)
                ),
                ensure_project_exists=MagicMock(
                    side_effect=lambda tid: asyncio.sleep(0, result="proj-2")
                ),
            ),
            _log_request=MagicMock(side_effect=lambda **kwargs: asyncio.sleep(0)),
        )
        fake_http_request = types.SimpleNamespace(
            headers={},
            url=types.SimpleNamespace(scheme="http", netloc="testserver"),
        )

        with (
            patch.object(api_routes, "drain_manager", mgr),
            patch.object(api_routes, "generation_handler", mock_handler),
        ):
            in_flight_task = asyncio.create_task(
                api_routes.flow_segment_image(
                    api_routes.FlowMediaToolRequest(mediaId="m-2"),
                    fake_http_request,
                    api_key="test-key",
                )
            )
            await asyncio.wait_for(started.wait(), 2)
            mgr.set_draining(True, reason="deploy", retry_after_seconds=4)
            self.assertEqual(mgr.get_status()["in_flight"], 1)
            self.assertFalse(mgr.get_status()["drained"])

            release.set()
            out = await in_flight_task
            self.assertEqual(out, {"mediaId": "m-2", "segments": [{"id": 1}]})
            self.assertEqual(mgr.get_status()["in_flight"], 0)
            self.assertTrue(mgr.get_status()["drained"])


if __name__ == "__main__":
    unittest.main()
