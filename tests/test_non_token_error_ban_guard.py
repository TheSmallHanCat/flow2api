import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import PAYGATE_TIER_TWO
from src.services.generation_handler import GenerationHandler


class NonTokenErrorBanGuardTests(unittest.IsolatedAsyncioTestCase):
    def _make_handler(self, image_error_msg: str):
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
        )
        token_manager = SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_usage=AsyncMock(),
            record_error=AsyncMock(),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        db = SimpleNamespace(
            update_token=AsyncMock(),
            get_token=AsyncMock(return_value=token),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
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

        async def _fake_image_gen(*args, **kwargs):
            gen_result = kwargs["generation_result"]
            gen_result["success"] = False
            gen_result["error_message"] = image_error_msg
            gen_result["error_emitted"] = True
            yield '{"error":"failed"}'

        handler._handle_image_generation = _fake_image_gen
        return handler, token_manager

    def test_should_count_token_error_exempts_proxy_and_captcha_faults(self):
        handler, _ = self._make_handler("")
        self.assertFalse(
            handler._should_count_token_error(
                "Generation failed: Failed to perform, curl: (56) CONNECT tunnel failed, response 503"
            )
        )
        self.assertFalse(
            handler._should_count_token_error(
                "Generation failed: Failed to obtain reCAPTCHA token for image upload"
            )
        )
        self.assertTrue(
            handler._should_count_token_error("HTTP Error 401: Unauthorized")
        )

    async def test_result_failure_path_skips_record_error_for_proxy_503(self):
        handler, token_manager = self._make_handler(
            "Flow API text request failed: Failed to perform, curl: (56) CONNECT tunnel failed, response 503"
        )
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_not_awaited()

    async def test_result_failure_path_skips_record_error_for_recaptcha_failure(self):
        handler, token_manager = self._make_handler(
            "Failed to obtain reCAPTCHA token for image upload"
        )
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_not_awaited()

    async def test_result_failure_path_still_records_genuine_token_errors(self):
        handler, token_manager = self._make_handler("HTTP Error 401: Unauthorized")
        chunks = [
            c
            async for c in handler.handle_generation(
                "nano-banana-3", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)
        token_manager.record_error.assert_awaited_once_with(1)


if __name__ == "__main__":
    unittest.main()
