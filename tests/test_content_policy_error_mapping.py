import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.core.models import Token
from src.services import generation_handler as generation_handler_module
from src.services.flow_current import is_content_policy_error
from src.services.generation_handler import GenerationHandler


class TestContentPolicyErrorMapping(unittest.IsolatedAsyncioTestCase):
    def test_content_policy_markers_exempt_from_token_error_count(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        for msg in (
            "Flow frontend RPC rejected: PUBLIC_ERROR_UNSAFE_GENERATION",
            "PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED",
            "PUBLIC_ERROR_MINOR_DETECTED",
            "PUBLIC_ERROR_CHILD_SAFETY",
            "content_policy_violation",
        ):
            err = RuntimeError(msg)
            self.assertTrue(is_content_policy_error(err), msg)
            self.assertFalse(handler._should_count_token_error(err), msg)

        generic_err = RuntimeError("HTTP 500 Internal Server Error")
        self.assertFalse(is_content_policy_error(generic_err))
        self.assertTrue(handler._should_count_token_error(generic_err))

    def test_create_error_response_supports_error_code(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        payload = json.loads(
            handler._create_error_response(
                "PUBLIC_ERROR_UNSAFE_GENERATION",
                status_code=400,
                error_code="content_policy_violation",
            )
        )
        self.assertEqual(payload["error"]["status_code"], 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertEqual(payload["error"]["code"], "content_policy_violation")

        default_payload = json.loads(handler._create_error_response("boom"))
        self.assertEqual(default_payload["error"]["status_code"], 500)
        self.assertEqual(default_payload["error"]["type"], "server_error")
        self.assertEqual(default_payload["error"]["code"], "generation_failed")

    async def test_handle_generation_returns_400_and_skips_record_error(self):
        token = Token(
            id=1,
            st="st-test",
            at="at-test",
            email="policy@example.com",
            is_active=True,
            image_enabled=True,
            video_enabled=True,
            current_project_id="proj-1",
            current_project_name="Proj 1",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(return_value=1),
            update_request_log=AsyncMock(),
        )
        token_manager = SimpleNamespace(
            db=db,
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            is_at_valid=AsyncMock(return_value=True),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=SimpleNamespace(prefill_remote_browser_pool=AsyncMock()),
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=db,
            concurrency_manager=concurrency_manager,
            proxy_manager=SimpleNamespace(),
        )

        async def _unsafe_gen(*args, **kwargs):
            if False:
                yield ""
            raise RuntimeError("PUBLIC_ERROR_UNSAFE_GENERATION")

        handler._handle_image_generation = _unsafe_gen

        chunks = []
        async for chunk in handler.handle_generation(
            model="gemini-3.1-flash-image-landscape",
            prompt="blocked prompt",
            stream=False,
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        payload = json.loads(chunks[0])
        self.assertEqual(payload["error"]["status_code"], 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertEqual(payload["error"]["code"], "content_policy_violation")
        token_manager.record_error.assert_not_awaited()

    async def test_video_poll_content_policy_failure_returns_400_without_retry_or_token_penalty(self):
        token = Token(
            id=7,
            st="st-test",
            at="at-test",
            email="video-policy@example.com",
            is_active=True,
            image_enabled=True,
            video_enabled=True,
            current_project_id="proj-video",
            current_project_name="Proj Video",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(return_value=11),
            update_request_log=AsyncMock(),
            update_task=AsyncMock(),
        )
        token_manager = SimpleNamespace(
            db=db,
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-video"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            is_at_valid=AsyncMock(return_value=True),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        failed_operation = {
            "status": "MEDIA_GENERATION_STATUS_FAILED",
            "operation": {
                "name": "op-policy-1",
                "error": {
                    "code": "PUBLIC_ERROR_UNSAFE_GENERATION",
                    "message": "违反安全政策",
                },
            },
        }
        flow_client = SimpleNamespace(
            prefill_remote_browser_pool=AsyncMock(),
            check_video_status=AsyncMock(return_value={"operations": [failed_operation]}),
        )
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=db,
            concurrency_manager=concurrency_manager,
            proxy_manager=SimpleNamespace(),
        )

        async def _fake_video_gen(
            token_arg,
            project_id,
            model_config,
            prompt,
            images,
            stream,
            *,
            generation_result=None,
            response_state=None,
            request_log_state=None,
            **kwargs,
        ):
            async for chunk in handler._poll_video_result(
                token_arg,
                project_id,
                [{"operation": {"name": "op-policy-1"}}],
                stream,
                generation_result=generation_result,
                response_state=response_state,
                request_log_state=request_log_state,
            ):
                yield chunk

        handler._handle_video_generation = _fake_video_gen

        with patch.object(generation_handler_module.asyncio, "sleep", AsyncMock()):
            chunks = []
            async for chunk in handler.handle_generation(
                model="veo_3_1_t2v_lite_portrait",
                prompt="blocked video prompt",
                stream=False,
            ):
                chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        payload = json.loads(chunks[0])
        self.assertEqual(payload["error"]["status_code"], 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertEqual(payload["error"]["code"], "content_policy_violation")
        self.assertIn("违反安全政策", payload["error"]["message"])
        self.assertNotIn("请重试", payload["error"]["message"])
        token_manager.record_error.assert_not_awaited()

    async def test_video_poll_non_policy_failure_keeps_502_retry_and_token_error(self):
        token = Token(
            id=8,
            st="st-test",
            at="at-test",
            email="video-fail@example.com",
            is_active=True,
            image_enabled=True,
            video_enabled=True,
            current_project_id="proj-video",
            current_project_name="Proj Video",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(return_value=12),
            update_request_log=AsyncMock(),
            update_task=AsyncMock(),
        )
        token_manager = SimpleNamespace(
            db=db,
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-video"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            is_at_valid=AsyncMock(return_value=True),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        failed_operation = {
            "status": "MEDIA_GENERATION_STATUS_FAILED",
            "operation": {
                "name": "op-fail-1",
                "error": {
                    "code": "INTERNAL_BACKEND_ERROR",
                    "message": "服务暂时不可用",
                },
            },
        }
        flow_client = SimpleNamespace(
            prefill_remote_browser_pool=AsyncMock(),
            check_video_status=AsyncMock(return_value={"operations": [failed_operation]}),
        )
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=db,
            concurrency_manager=concurrency_manager,
            proxy_manager=SimpleNamespace(),
        )

        async def _fake_video_gen(
            token_arg,
            project_id,
            model_config,
            prompt,
            images,
            stream,
            *,
            generation_result=None,
            response_state=None,
            request_log_state=None,
            **kwargs,
        ):
            async for chunk in handler._poll_video_result(
                token_arg,
                project_id,
                [{"operation": {"name": "op-fail-1"}}],
                stream,
                generation_result=generation_result,
                response_state=response_state,
                request_log_state=request_log_state,
            ):
                yield chunk

        handler._handle_video_generation = _fake_video_gen

        with patch.object(generation_handler_module.asyncio, "sleep", AsyncMock()):
            chunks = []
            async for chunk in handler.handle_generation(
                model="veo_3_1_t2v_lite_portrait",
                prompt="normal video prompt",
                stream=False,
            ):
                chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        payload = json.loads(chunks[0])
        self.assertEqual(payload["error"]["status_code"], 502)
        self.assertEqual(payload["error"]["type"], "server_error")
        self.assertEqual(payload["error"]["code"], "generation_failed")
        self.assertIn("请重试", payload["error"]["message"])
        token_manager.record_error.assert_awaited_once_with(token.id)

    async def test_unemitted_generation_result_content_policy_failure_uses_policy_error_code(self):
        token = Token(
            id=9,
            st="st-test",
            at="at-test",
            email="result-policy@example.com",
            is_active=True,
            image_enabled=True,
            video_enabled=True,
            current_project_id="proj-1",
            current_project_name="Proj 1",
        )
        db = SimpleNamespace(
            add_request_log=AsyncMock(return_value=13),
            update_request_log=AsyncMock(),
        )
        token_manager = SimpleNamespace(
            db=db,
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_error=AsyncMock(),
            record_usage=AsyncMock(),
            is_at_valid=AsyncMock(return_value=True),
        )
        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        handler = GenerationHandler(
            flow_client=SimpleNamespace(prefill_remote_browser_pool=AsyncMock()),
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=db,
            concurrency_manager=concurrency_manager,
            proxy_manager=SimpleNamespace(),
        )

        async def _unemitted_policy_failure(
            *args,
            generation_result=None,
            **kwargs,
        ):
            if False:
                yield ""
            generation_result.update(
                success=False,
                error_message="PUBLIC_ERROR_PROMINENT_PEOPLE_FILTER_FAILED",
                error_emitted=False,
                status_code=400,
                count_token_error=False,
            )

        handler._handle_image_generation = _unemitted_policy_failure

        chunks = []
        async for chunk in handler.handle_generation(
            model="gemini-3.1-flash-image-landscape",
            prompt="blocked prompt",
            stream=False,
        ):
            chunks.append(chunk)

        self.assertEqual(len(chunks), 1)
        payload = json.loads(chunks[0])
        self.assertEqual(payload["error"]["status_code"], 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertEqual(payload["error"]["code"], "content_policy_violation")
        token_manager.record_error.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
