import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import PAYGATE_TIER_TWO
from src.core.config import config
from src.services.flow_client import FlowClient, TRANSPORT_FAULT_MARKERS
from src.services.generation_handler import (
    NON_TOKEN_FAULT_MARKERS,
    GenerationHandler,
)


class NonTokenErrorBanGuardTests(unittest.IsolatedAsyncioTestCase):
    def _make_handler(self, image_error_msg: str = "", image_exception: Exception = None):
        token = SimpleNamespace(
            id=1,
            email="acct@example.com",
            at="at-token",
            st="st-token",
            google_cookies='[{"name":"SID","value":"v","domain":".google.com"}]',
            current_project_id="proj-1",
            user_paygate_tier=PAYGATE_TIER_TWO,
            image_concurrency=-1,
            video_concurrency=-1,
        )
        flow_client = SimpleNamespace(
            _get_retry_reason=Mock(return_value=None),
            prefill_remote_browser_pool=AsyncMock(),
            generate_video_text=AsyncMock(
                return_value={
                    "operations": [
                        {
                            "operation": {"name": "op-1"},
                            "sceneId": "scene-1",
                        }
                    ]
                }
            ),
            check_video_status=AsyncMock(),
        )
        token_manager = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            record_error=AsyncMock(),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
            clear_quota_cooldown=Mock(),
            mark_quota_cooldown=Mock(),
            mark_risk_cooldown=Mock(),
        )
        db = SimpleNamespace(
            update_token=AsyncMock(),
            get_token=AsyncMock(return_value=token),
            create_task=AsyncMock(),
            update_task=AsyncMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client,
            token_manager,
            load_balancer,
            db,
            concurrency_manager,
            proxy_manager=None,
        )
        handler._log_request = AsyncMock(return_value=1)
        handler._update_request_log_progress = AsyncMock()

        if image_exception is not None:

            async def _raising_image_gen(*args, **kwargs):
                if False:
                    yield ""
                raise image_exception

            handler._handle_image_generation = _raising_image_gen
        elif image_error_msg:

            async def _fake_image_gen(*args, **kwargs):
                gen_result = kwargs["generation_result"]
                handler._mark_generation_failed(gen_result, image_error_msg)
                yield '{"error":"failed"}'

            handler._handle_image_generation = _fake_image_gen

        return handler, token_manager, flow_client

    def test_module_markers_include_flow_client_transport_markers(self):
        self.assertIsInstance(NON_TOKEN_FAULT_MARKERS, tuple)
        for marker in TRANSPORT_FAULT_MARKERS:
            self.assertIn(marker, NON_TOKEN_FAULT_MARKERS)

        client = FlowClient(proxy_manager=None)
        self.assertTrue(
            client._is_proxy_connection_error(
                Exception("Tunnel connection failed: 503 Service Unavailable")
            )
        )
        self.assertTrue(
            client._is_proxy_connection_error(
                Exception("curl: (97) proxy handshake error")
            )
        )
        self.assertTrue(
            client._is_retryable_network_error(
                "curl: (60) SSL certificate problem: unable to get local issuer certificate"
            )
        )
        self.assertTrue(client._is_timeout_error(TimeoutError()))

    def test_should_count_token_error_exempts_transport_proxy_captcha_and_timeouts(
        self,
    ):
        handler, _, _ = self._make_handler()
        non_token_cases = [
            "Flow API request failed: Tunnel connection failed: 503 Service Unavailable",
            "Generation failed: Failed to perform, curl: (56) CONNECT tunnel failed, response 503",
            "Failed to perform, curl: (5) Could not resolve proxy: proxy.local",
            "Failed to perform, curl: (6) Could not resolve host: aisandbox-pa.googleapis.com",
            "Failed to perform, curl: (7) Failed to connect to 127.0.0.1 port 7890",
            "Failed to perform, curl: (28) Operation timed out after 30001 milliseconds",
            "Failed to perform, curl: (35) TLS connect error",
            "Failed to perform, curl: (52) Empty reply from server",
            "Failed to perform, curl: (60) SSL certificate problem",
            "Failed to perform, curl: (97) Proxy handshake error",
            "ProxyError: Cannot connect to proxy",
            "Connection reset by peer",
            "Connection refused",
            "Empty reply from server",
            "OpenSSL SSL_ERROR_SYSCALL",
            "Could not resolve host: labs.google",
            "Could not resolve proxy: upstream-proxy",
            "Proxy handshake timed out",
            "TUNNEL CONNECTION FAILED: 503 SERVICE UNAVAILABLE",
            "CURL: (56) CONNECT TUNNEL FAILED",
            "PROXYERROR: upstream unavailable",
            "SSL_ERROR_SYSCALL while reading response",
            "视频生成超时 (超过 600 秒仍未完成)",
            "视频状态查询超时",
            "Generation failed: Failed to obtain reCAPTCHA token for image upload",
            TimeoutError(),
            asyncio.TimeoutError(),
        ]
        for err in non_token_cases:
            with self.subTest(error=err):
                self.assertFalse(handler._should_count_token_error(err))

        chained = Exception("")
        chained.__cause__ = TimeoutError()
        self.assertFalse(handler._should_count_token_error(chained))

    def test_should_count_token_error_counts_empty_none_and_genuine_auth_errors(self):
        handler, _, _ = self._make_handler()
        token_error_cases = [
            None,
            "",
            "   ",
            "HTTP Error 401: Unauthorized",
            "HTTP Error 403: Forbidden",
            "invalid token",
            "session expired",
            "token expired or revoked",
            "MODEL_ACCESS_DENIED",
            RuntimeError("HTTP Error 401: Unauthorized"),
            RuntimeError("HTTP Error 403: Forbidden"),
        ]
        for err in token_error_cases:
            with self.subTest(error=err):
                self.assertTrue(handler._should_count_token_error(err))

    async def test_exception_path_skips_record_error_for_proxy_and_timeout_faults(self):
        faults = [
            RuntimeError(
                "Flow API request failed: Tunnel connection failed: 503 Service Unavailable"
            ),
            RuntimeError("Failed to perform, curl: (5) Could not resolve proxy"),
            RuntimeError("Failed to perform, curl: (6) Could not resolve host"),
            RuntimeError("Failed to perform, curl: (60) SSL certificate problem"),
            RuntimeError("Failed to perform, curl: (97) proxy handshake error"),
            RuntimeError("Connection reset by peer"),
            RuntimeError("Empty reply from server"),
            RuntimeError("SSL_ERROR_SYSCALL"),
            TimeoutError(),
            RuntimeError("Failed to obtain reCAPTCHA token for image upload"),
        ]
        for exc in faults:
            with self.subTest(exc=repr(exc)):
                handler, token_manager, _ = self._make_handler(image_exception=exc)
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        "nano-banana-3", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)
                token_manager.record_error.assert_not_awaited()

    async def test_exception_path_still_records_genuine_token_errors(self):
        for exc in (
            RuntimeError("HTTP Error 401: Unauthorized"),
            RuntimeError("HTTP Error 403: Forbidden"),
            RuntimeError("session expired"),
        ):
            with self.subTest(exc=str(exc)):
                handler, token_manager, _ = self._make_handler(image_exception=exc)
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        "nano-banana-3", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)
                token_manager.record_error.assert_awaited_once_with(1)

    async def test_result_failure_path_skips_record_error_for_proxy_503(self):
        for err_msg in (
            "Flow API text request failed: Failed to perform, curl: (56) CONNECT tunnel failed, response 503",
            "Flow API request failed: Tunnel connection failed: 503 Service Unavailable",
        ):
            with self.subTest(err_msg=err_msg):
                handler, token_manager, _ = self._make_handler(image_error_msg=err_msg)
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        "nano-banana-3", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)
                token_manager.record_error.assert_not_awaited()

    async def test_result_failure_path_still_records_genuine_token_errors(self):
        handler, token_manager, _ = self._make_handler(
            image_error_msg="HTTP Error 401: Unauthorized"
        )
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_awaited_once_with(1)

    async def test_client_input_validation_errors_skip_record_error(self):
        validation_cases = [
            ("veo_3_1_i2v_s_fast_fl", None, None, "首尾帧模型需要"),
            (
                "veo_3_1_r2v_fast",
                [b"1", b"2", b"3", b"4"],
                None,
                "多图视频模型最多支持",
            ),
            ("omni", [b"1", b"2", b"3", b"4"], None, "Omni 模型最多支持"),
            ("veo_3_1_extend", None, None, "视频续写需要提供源视频"),
            ("gemini-flow-layers", None, None, "图像拆图层需要至少提供"),
            ("gemini-flow-segments", None, None, "对象分割需要至少提供"),
        ]
        for model, images, video_media_id, expected_substring in validation_cases:
            with self.subTest(model=model):
                handler, token_manager, _ = self._make_handler()
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        model,
                        "test prompt",
                        images=images,
                        stream=False,
                        video_media_id=video_media_id,
                    )
                ]
                self.assertEqual(len(chunks), 1)
                payload = json.loads(chunks[0])
                self.assertIn(expected_substring, payload["error"]["message"])
                token_manager.record_error.assert_not_awaited()

    async def test_poll_video_result_transport_and_timeout_faults_skip_record_error(
        self,
    ):
        async def _no_sleep(_seconds):
            return None

        # Case 1: consecutive poll failures caused by urllib proxy 503
        handler, token_manager, flow_client = self._make_handler()
        flow_client.check_video_status.side_effect = RuntimeError(
            "Flow API request failed: Tunnel connection failed: 503 Service Unavailable"
        )
        with (
            patch.object(
                type(config), "poll_interval", new_callable=PropertyMock, return_value=0.1
            ),
            patch.object(
                type(config), "video_timeout", new_callable=PropertyMock, return_value=2
            ),
            patch(
                "src.services.generation_handler.asyncio.sleep", side_effect=_no_sleep
            ),
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo_3_1_t2v_fast_landscape", "a drifting cloud", stream=False
                )
            ]
        self.assertEqual(len(chunks), 1)
        self.assertIn("Tunnel connection failed", json.loads(chunks[0])["error"]["message"])
        token_manager.record_error.assert_not_awaited()

        # Case 2: consecutive poll failures caused by empty TimeoutError()
        handler, token_manager, flow_client = self._make_handler()
        flow_client.check_video_status.side_effect = TimeoutError()
        with (
            patch.object(
                type(config), "poll_interval", new_callable=PropertyMock, return_value=0.1
            ),
            patch.object(
                type(config), "video_timeout", new_callable=PropertyMock, return_value=2
            ),
            patch(
                "src.services.generation_handler.asyncio.sleep", side_effect=_no_sleep
            ),
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo_3_1_t2v_fast_landscape", "a drifting cloud", stream=False
                )
            ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_not_awaited()

        # Case 3: video polling budget exhausted while still pending (504 timeout)
        handler, token_manager, flow_client = self._make_handler()
        flow_client.check_video_status.return_value = {
            "operations": [
                {
                    "status": "MEDIA_GENERATION_STATUS_PENDING",
                    "operation": {"name": "op-1"},
                }
            ]
        }
        with (
            patch.object(
                type(config), "poll_interval", new_callable=PropertyMock, return_value=0.1
            ),
            patch.object(
                type(config), "video_timeout", new_callable=PropertyMock, return_value=0.2
            ),
            patch(
                "src.services.generation_handler.asyncio.sleep", side_effect=_no_sleep
            ),
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo_3_1_t2v_fast_landscape", "a drifting cloud", stream=False
                )
            ]
        self.assertEqual(len(chunks), 1)
        self.assertIn("视频生成超时", json.loads(chunks[0])["error"]["message"])
        token_manager.record_error.assert_not_awaited()

        # Case 4: genuine 401 auth errors during video polling STILL count against token
        handler, token_manager, flow_client = self._make_handler()
        flow_client.check_video_status.side_effect = RuntimeError(
            "HTTP Error 401: Unauthorized"
        )
        with (
            patch.object(
                type(config), "poll_interval", new_callable=PropertyMock, return_value=0.1
            ),
            patch.object(
                type(config), "video_timeout", new_callable=PropertyMock, return_value=2
            ),
            patch(
                "src.services.generation_handler.asyncio.sleep", side_effect=_no_sleep
            ),
        ):
            chunks = [
                c
                async for c in handler.handle_generation(
                    "veo_3_1_t2v_fast_landscape", "a drifting cloud", stream=False
                )
            ]
        self.assertEqual(len(chunks), 1)
        self.assertIn("401", json.loads(chunks[0])["error"]["message"])
        token_manager.record_error.assert_awaited_once_with(1)

    async def test_deprecated_model_key_exempts_token_error_on_exception_and_result_paths(
        self,
    ):
        deprecated_error = (
            "Flow frontend RPC rejected: rpc=YhhmEf, code=[3, None, "
            "[['type.googleapis.com/google.rpc.ErrorInfo', ['DEPRECATED_MODEL_KEY']]]]"
        )

        handler, _, _ = self._make_handler()
        self.assertFalse(handler._should_count_token_error(deprecated_error))
        self.assertFalse(
            handler._should_count_token_error(RuntimeError(deprecated_error))
        )

        handler, token_manager, _ = self._make_handler(
            image_exception=RuntimeError(deprecated_error)
        )
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_not_awaited()

        handler, token_manager, _ = self._make_handler(
            image_error_msg=deprecated_error
        )
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_not_awaited()

    async def test_daily_and_per_model_quota_errors_exempt_token_error(self):
        self.assertIn(
            "public_error_per_model_daily_quota_reached", NON_TOKEN_FAULT_MARKERS
        )
        self.assertIn("public_error_daily_quota_reached", NON_TOKEN_FAULT_MARKERS)

        quota_errors = (
            "Flow frontend RPC rejected: rpc=ogiZ0b, error=PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED",
            "Flow frontend RPC rejected: rpc=ogiZ0b, error=PUBLIC_ERROR_DAILY_QUOTA_REACHED",
        )
        for quota_error in quota_errors:
            with self.subTest(error=quota_error):
                handler, _, _ = self._make_handler()
                self.assertFalse(handler._should_count_token_error(quota_error))
                self.assertFalse(
                    handler._should_count_token_error(RuntimeError(quota_error))
                )

                # Exception path (triggers quota cooldown failover without refreshing credits or recording error)
                handler, token_manager, _ = self._make_handler(
                    image_exception=RuntimeError(quota_error)
                )
                handler._refresh_token_credits = AsyncMock(return_value=100)
                first_token = handler.load_balancer.select_token.return_value
                handler.load_balancer.select_token = AsyncMock(
                    side_effect=[first_token, None]
                )
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        "nano-banana-3", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)
                token_manager.record_error.assert_not_awaited()
                handler._refresh_token_credits.assert_not_awaited()
                handler.load_balancer.mark_quota_cooldown.assert_called_once_with(
                    1, "image", credits=None
                )

                # Result-failure path
                handler, token_manager, _ = self._make_handler(
                    image_error_msg=quota_error
                )
                chunks = [
                    c
                    async for c in handler.handle_generation(
                        "nano-banana-3", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)
                token_manager.record_error.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
