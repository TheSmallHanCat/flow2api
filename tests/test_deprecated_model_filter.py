"""Unit tests for deprecated Flow model router filtering and DEPRECATED_MODEL_KEY ban exemption."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.api import routes as api_routes
from src.core.model_resolver import get_base_model_aliases
from src.services.generation_handler import (
    GenerationHandler,
    MODEL_CONFIG,
    _is_active_flow_video_model_key,
)


class DeprecatedModelFilterTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_handle_generation_rejects_deprecated_model_before_token_selection(self):
        load_balancer = SimpleNamespace(select_token=AsyncMock())
        token_manager = SimpleNamespace(record_error=AsyncMock())
        flow_client = SimpleNamespace(clear_request_fingerprint=MagicMock())
        handler = GenerationHandler(
            flow_client=flow_client,
            token_manager=token_manager,
            load_balancer=load_balancer,
            db=SimpleNamespace(),
            concurrency_manager=None,
            proxy_manager=None,
        )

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
        self.assertIn("DEPRECATED_MODEL_KEY", body["error"]["message"])

    def test_deprecated_model_key_upstream_error_does_not_count_as_token_error(self):
        handler = GenerationHandler(
            flow_client=SimpleNamespace(),
            token_manager=SimpleNamespace(),
            load_balancer=SimpleNamespace(),
            db=SimpleNamespace(),
            concurrency_manager=None,
            proxy_manager=None,
        )
        err = (
            "生成失败: Flow frontend RPC rejected: rpc=YhhmEf, "
            "code=[3, None, [['type.googleapis.com/google.rpc.ErrorInfo', ['DEPRECATED_MODEL_KEY']]]]"
        )
        self.assertFalse(handler._should_count_token_error(err))


if __name__ == "__main__":
    unittest.main()
