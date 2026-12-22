"""Unit tests for deprecated Flow model router filtering and DEPRECATED_MODEL_KEY ban exemption."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routes as api_routes
from src.core.auth import verify_api_key_flexible
from src.core.model_resolver import get_base_model_aliases
from src.services.generation_handler import (
    GenerationHandler,
    MODEL_CONFIG,
    _is_active_flow_video_model_key,
    _mark_deprecated_flow_models,
)


def _make_stub_handler():
    load_balancer = SimpleNamespace(
        select_token=AsyncMock(),
        release_pending=AsyncMock(),
    )
    token_manager = SimpleNamespace(
        ensure_valid_token=AsyncMock(),
        ensure_project_exists=AsyncMock(return_value="proj-1"),
        record_error=AsyncMock(),
        record_usage=AsyncMock(),
        record_success=AsyncMock(),
    )
    flow_client = SimpleNamespace(
        clear_request_fingerprint=MagicMock(),
        prefill_remote_browser_pool=AsyncMock(),
    )
    db = SimpleNamespace(
        add_request_log=AsyncMock(return_value=1),
        update_request_log=AsyncMock(),
    )
    handler = GenerationHandler(
        flow_client=flow_client,
        token_manager=token_manager,
        load_balancer=load_balancer,
        db=db,
        concurrency_manager=None,
        proxy_manager=None,
    )
    return handler, load_balancer, token_manager, flow_client


class DeprecatedModelFilterTests(unittest.IsolatedAsyncioTestCase):
    def _build_test_client(self, handler: GenerationHandler) -> TestClient:
        prev_handler = api_routes.generation_handler
        api_routes.set_generation_handler(handler)
        self.addCleanup(api_routes.set_generation_handler, prev_handler)

        app = FastAPI()
        app.include_router(api_routes.router)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "test-key"
        return TestClient(app)

    def test_retired_flow_video_models_are_marked_deprecated_and_unlisted(self):
        retired = (
            "veo-3.1-fast",
            "veo-3.1-fast-8s-landscape",
            "veo-3.1-quality",
            "veo-3.1-quality-8s-landscape",
            "veo-3.1-fast-extend",
            "veo-3.1-quality-extend",
            "veo-3.1-lite-extend",
            "omni-1.1-flash",
            "omni-1.1-flash-8s-landscape",
            "veo_3_1_t2v_fast_landscape",
        )
        for model_id in retired:
            with self.subTest(model_id=model_id):
                cfg = MODEL_CONFIG[model_id]
                self.assertTrue(cfg.get("deprecated"), f"{model_id} should be deprecated")
                self.assertFalse(cfg.get("listed", False), f"{model_id} should be unlisted")
                expected_replacement = (
                    "omni-1.2-flash-extend"
                    if cfg.get("video_type") == "extend"
                    else "omni-1.2-flash"
                )
                self.assertEqual(cfg.get("replacement"), expected_replacement)

    def test_active_flow_models_remain_listed_and_not_deprecated(self):
        active_listed = (
            "omni-1.2-flash",
            "omni-1.2-flash-extend",
            "veo-3.1-lite",
            "nano-banana-3",
            "gemini-3.1-flash-image",
            "gemini-3.1-flash-lite-image",
            "gemini-3.0-pro-image",
            "gemini-flow-svg",
            "gemini-flow-layers",
            "gemini-flow-segments",
        )
        for model_id in active_listed:
            with self.subTest(model_id=model_id):
                cfg = MODEL_CONFIG[model_id]
                self.assertFalse(cfg.get("deprecated", False), f"{model_id} should be active")
                self.assertTrue(cfg.get("listed", False), f"{model_id} should be listed")

        # Concrete active video variants
        for variant in (
            "omni-1.2-flash-8s-landscape",
            "omni-1.2-flash-extend-6s-portrait",
            "veo-3.1-lite-8s-landscape",
            "veo-3.1-lite-i2v-4s-landscape",
            "veo-3.1-lite-r2v-8s-landscape",
        ):
            with self.subTest(variant=variant):
                self.assertFalse(MODEL_CONFIG[variant].get("deprecated", False))

    def test_active_video_key_helper(self):
        self.assertTrue(_is_active_flow_video_model_key("macaron_cookie_t2v_8s"))
        self.assertTrue(_is_active_flow_video_model_key("macaron_cookie_extend_6s_360p"))
        self.assertTrue(_is_active_flow_video_model_key("veo_3_1_t2v_lite"))
        self.assertTrue(_is_active_flow_video_model_key("veo_3_1_i2v_s_lite_4s_fl"))
        self.assertFalse(_is_active_flow_video_model_key("veo_3_1_t2v_fast"))
        self.assertFalse(_is_active_flow_video_model_key("veo_3_1_t2v"))
        self.assertFalse(_is_active_flow_video_model_key("veo_3_1_extension_lite"))
        self.assertFalse(_is_active_flow_video_model_key("abra_t2v_8s"))

    def test_mark_deprecated_checks_reference_model_key(self):
        synthetic_id = "__test_active_model_with_retired_ref__"
        MODEL_CONFIG[synthetic_id] = {
            "type": "video",
            "video_type": "omni",
            "model_key": "macaron_cookie_t2v_8s",
            "reference_model_key": "abra_r2v_8s",
            "listed": True,
        }
        try:
            _mark_deprecated_flow_models()
            cfg = MODEL_CONFIG[synthetic_id]
            self.assertTrue(cfg.get("deprecated"))
            self.assertFalse(cfg.get("listed"))
            self.assertEqual(cfg.get("replacement"), "omni-1.2-flash")
        finally:
            MODEL_CONFIG.pop(synthetic_id, None)

    def test_aliases_exclude_retired_video_models(self):
        aliases = get_base_model_aliases()
        self.assertIn("omni-1.2-flash", aliases)
        self.assertIn("omni-1.2-flash-extend", aliases)
        self.assertIn("veo-3.1-lite", aliases)
        for retired in (
            "veo-3.1-fast",
            "veo-3.1-quality",
            "veo-3.1-fast-extend",
            "veo-3.1-quality-extend",
            "veo-3.1-lite-extend",
        ):
            self.assertNotIn(retired, aliases)

    def test_catalog_cache_excludes_deprecated_models(self):
        catalog = api_routes._ensure_model_catalog_cache()
        openai_ids = {item["id"] for item in catalog["openai_catalog"]}
        self.assertIn("omni-1.2-flash", openai_ids)
        self.assertIn("omni-1.2-flash-extend", openai_ids)
        self.assertIn("veo-3.1-lite", openai_ids)
        self.assertNotIn("veo-3.1-fast", openai_ids)
        self.assertNotIn("veo-3.1-quality", openai_ids)
        self.assertNotIn("veo-3.1-lite-extend", openai_ids)
        self.assertNotIn("omni-1.1-flash", openai_ids)

    def test_aliases_endpoint_returns_only_active_video_aliases(self):
        handler, _, _, _ = _make_stub_handler()
        client = self._build_test_client(handler)

        resp = client.get("/v1/models/aliases")
        self.assertEqual(resp.status_code, 200)
        alias_ids = {item["id"] for item in resp.json()["data"]}
        self.assertIn("omni-1.2-flash", alias_ids)
        self.assertIn("omni-1.2-flash-extend", alias_ids)
        self.assertIn("veo-3.1-lite", alias_ids)
        for retired in (
            "veo-3.1-fast",
            "veo-3.1-quality",
            "veo-3.1-fast-extend",
            "veo-3.1-quality-extend",
            "veo-3.1-lite-extend",
        ):
            self.assertNotIn(retired, alias_ids)

    def test_retired_models_reject_before_loading_reference_images(self):
        handler, *_ = _make_stub_handler()
        client = self._build_test_client(handler)
        image = "https://example.invalid/reference.png"
        gemini = {"contents": [{"parts": [{"fileData": {
            "mimeType": "image/png", "fileUri": image,
        }}]}]}
        with patch.object(api_routes, "retrieve_image_data", return_value=None) as load:
            for path, payload in (
                ("/v1/chat/completions", {
                    "model": "veo-3.1-fast",
                    "messages": [{"role": "user", "content": "ocean"}],
                    "image": image,
                }),
                ("/v1beta/models/veo-3.1-fast:generateContent", gemini),
                ("/v1beta/models/veo-3.1-fast:streamGenerateContent", gemini),
            ):
                with self.subTest(path=path):
                    self.assertEqual(client.post(path, json=payload).status_code, 410)
            load.assert_not_awaited()

    def test_openai_chat_completions_returns_http_410_for_deprecated_model_stream_and_non_stream(self):
        handler, load_balancer, token_manager, _ = _make_stub_handler()
        client = self._build_test_client(handler)

        for stream in (False, True):
            with self.subTest(stream=stream):
                resp = client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "veo-3.1-fast",
                        "messages": [{"role": "user", "content": "ocean wave"}],
                        "stream": stream,
                    },
                )
                self.assertEqual(resp.status_code, 410)
                self.assertIn("application/json", resp.headers.get("content-type", ""))
                body = resp.json()
                self.assertEqual(body["error"]["type"], "invalid_request_error")
                self.assertEqual(body["error"]["code"], "model_deprecated")
                self.assertIn("DEPRECATED_MODEL_KEY", body["error"]["message"])
                self.assertIn("omni-1.2-flash", body["error"]["message"])

        load_balancer.select_token.assert_not_awaited()
        token_manager.record_error.assert_not_awaited()

    def test_gemini_generate_and_stream_return_http_410_with_failed_precondition(self):
        handler, load_balancer, token_manager, _ = _make_stub_handler()
        client = self._build_test_client(handler)

        payload = {
            "contents": [{"role": "user", "parts": [{"text": "ocean wave"}]}],
        }
        for path in (
            "/v1beta/models/veo-3.1-fast:generateContent",
            "/v1beta/models/veo-3.1-fast:streamGenerateContent",
            "/v1beta/models/veo-3.1-fast:streamGenerateContent?alt=sse",
        ):
            with self.subTest(path=path):
                resp = client.post(path, json=payload)
                self.assertEqual(resp.status_code, 410)
                self.assertIn("application/json", resp.headers.get("content-type", ""))
                body = resp.json()
                self.assertEqual(body["error"]["code"], 410)
                self.assertEqual(body["error"]["status"], "FAILED_PRECONDITION")
                self.assertIn("DEPRECATED_MODEL_KEY", body["error"]["message"])
                self.assertIn("omni-1.2-flash", body["error"]["message"])

        load_balancer.select_token.assert_not_awaited()
        token_manager.record_error.assert_not_awaited()

    async def test_handle_generation_rejects_deprecated_model_before_token_selection(self):
        handler, load_balancer, token_manager, _ = _make_stub_handler()

        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                model="veo-3.1-fast-8s-landscape",
                prompt="ocean wave",
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        payload = json.loads(chunks[0])
        self.assertEqual(payload["error"]["status_code"], 410)
        self.assertIn("DEPRECATED_MODEL_KEY", payload["error"]["message"])
        self.assertIn("omni-1.2-flash", payload["error"]["message"])
        load_balancer.select_token.assert_not_awaited()
        token_manager.record_error.assert_not_awaited()

    async def test_get_gemini_model_returns_410_for_deprecated_model(self):
        response = await api_routes.get_gemini_model("veo-3.1-fast", api_key="test")
        self.assertEqual(response.status_code, 410)
        body = json.loads(response.body.decode("utf-8"))
        self.assertEqual(body["error"]["code"], 410)
        self.assertEqual(body["error"]["status"], "FAILED_PRECONDITION")
        self.assertIn("DEPRECATED_MODEL_KEY", body["error"]["message"])

    def test_deprecated_model_key_upstream_error_does_not_count_as_token_error(self):
        handler, _, _, _ = _make_stub_handler()
        err = (
            "生成失败: Flow frontend RPC rejected: rpc=YhhmEf, "
            "code=[3, None, [['type.googleapis.com/google.rpc.ErrorInfo', ['DEPRECATED_MODEL_KEY']]]]"
        )
        self.assertFalse(handler._should_count_token_error(err))

    async def test_handle_generation_deprecated_model_key_skips_record_error_on_both_failure_paths(self):
        token = SimpleNamespace(
            id=7,
            email="test@example.com",
            at="token-at",
            user_paygate_tier="PAYGATE_TIER_ONE",
            google_cookies=None,
        )
        deprecated_err = (
            "Flow frontend RPC rejected: rpc=YhhmEf, "
            "code=[3, None, [['type.googleapis.com/google.rpc.ErrorInfo', ['DEPRECATED_MODEL_KEY']]]]"
        )

        # 1) Exception path
        handler_exc, lb_exc, tm_exc, _ = _make_stub_handler()
        lb_exc.select_token.return_value = token
        tm_exc.ensure_valid_token.return_value = token

        async def _raise_deprecated(*args, **kwargs):
            raise RuntimeError(deprecated_err)
            yield  # pragma: no cover

        with patch.object(handler_exc, "_handle_video_generation", side_effect=_raise_deprecated):
            chunks = [
                chunk
                async for chunk in handler_exc.handle_generation(
                    model="omni-1.2-flash-8s-landscape",
                    prompt="ocean wave",
                    stream=False,
                )
            ]
        self.assertTrue(chunks)
        tm_exc.record_error.assert_not_awaited()

        # 2) Result-failure path (not generation_result["success"])
        handler_res, lb_res, tm_res, _ = _make_stub_handler()
        lb_res.select_token.return_value = token
        tm_res.ensure_valid_token.return_value = token

        async def _fail_result_deprecated(*args, **kwargs):
            generation_result = kwargs.get("generation_result")
            handler_res._mark_generation_failed(generation_result, f"生成失败: {deprecated_err}")
            yield handler_res._create_error_response(f"生成失败: {deprecated_err}", status_code=500)

        with patch.object(handler_res, "_handle_video_generation", side_effect=_fail_result_deprecated):
            chunks = [
                chunk
                async for chunk in handler_res.handle_generation(
                    model="omni-1.2-flash-8s-landscape",
                    prompt="ocean wave",
                    stream=False,
                )
            ]
        self.assertTrue(chunks)
        tm_res.record_error.assert_not_awaited()

        # 3) Control: non-exempt result failure still records token error
        handler_ctrl, lb_ctrl, tm_ctrl, _ = _make_stub_handler()
        lb_ctrl.select_token.return_value = token
        tm_ctrl.ensure_valid_token.return_value = token

        async def _fail_result_generic(*args, **kwargs):
            generation_result = kwargs.get("generation_result")
            handler_ctrl._mark_generation_failed(generation_result, "生成失败: upstream 500 internal error")
            yield handler_ctrl._create_error_response("生成失败: upstream 500 internal error", status_code=500)

        with patch.object(handler_ctrl, "_handle_video_generation", side_effect=_fail_result_generic):
            chunks = [
                chunk
                async for chunk in handler_ctrl.handle_generation(
                    model="omni-1.2-flash-8s-landscape",
                    prompt="ocean wave",
                    stream=False,
                )
            ]
        self.assertTrue(chunks)
        tm_ctrl.record_error.assert_awaited_once_with(token.id)


if __name__ == "__main__":
    unittest.main()
