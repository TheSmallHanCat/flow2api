import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from src.core.model_resolver import resolve_model_name
from src.core.models import ChatCompletionRequest, GenerationConfigParam
from src.services.flow_frontend import FlowFrontendMixin
from src.services.generation_handler import GenerationHandler, MODEL_CONFIG


class NanoBanana3AndAspectsTests(unittest.TestCase):
    def test_all_14_aspect_ratios_registered_for_all_three_models(self):
        expected_aspects = [
            "eight-one",
            "four-one",
            "ultrawide",
            "landscape",
            "three-two",
            "four-three",
            "five-four",
            "square",
            "four-five",
            "three-four",
            "two-three",
            "portrait",
            "one-four",
            "one-eight",
        ]
        self.assertEqual(
            FlowFrontendMixin._map_frontend_image_aspect_ratio("IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE"),
            14,
        )
        self.assertEqual(
            FlowFrontendMixin._map_frontend_image_aspect_ratio("IMAGE_ASPECT_RATIO_ULTRAWIDE"),
            10,
        )

        for prefix, upstream_name in (
            ("nano-banana-3", "BELUGA_THINKING_MED"),
            ("gemini-3.1-flash-image", "BELUGA"),
            ("gemini-3.1-flash-lite-image", "HARBOR_SEAL"),
        ):
            for aspect in expected_aspects:
                for suffix, upsample in (
                    ("", None),
                    ("-2k", "UPSAMPLE_IMAGE_RESOLUTION_2K"),
                    ("-4k", "UPSAMPLE_IMAGE_RESOLUTION_4K"),
                ):
                    model_id = f"{prefix}-{aspect}{suffix}"
                    self.assertIn(model_id, MODEL_CONFIG, f"Missing {model_id}")
                    cfg = MODEL_CONFIG[model_id]
                    self.assertEqual(cfg["model_name"], upstream_name)
                    self.assertEqual(cfg.get("upsample"), upsample)

    def test_nano_banana_3_aliases_and_dynamic_aspect_resolution(self):
        req_21_9_4k = ChatCompletionRequest(
            model="nano-banana-3",
            generationConfig=GenerationConfigParam(
                imageConfig={"aspectRatio": "21:9", "imageSize": "4k"}
            ),
        )
        self.assertEqual(
            resolve_model_name("nano-banana-3", request=req_21_9_4k, model_config=MODEL_CONFIG),
            "nano-banana-3-ultrawide-4k",
        )

        req_8_1_2k = ChatCompletionRequest(
            model="nano-banana-2.1",
            generationConfig=GenerationConfigParam(
                imageConfig={"aspectRatio": "8:1", "imageSize": "2k"}
            ),
        )
        self.assertEqual(
            resolve_model_name("nano-banana-2.1", request=req_8_1_2k, model_config=MODEL_CONFIG),
            "gemini-3.1-flash-image-eight-one-2k",
        )

    def test_legacy_pro_model_size_inference_stays_within_supported_aspects(self):
        resolved = resolve_model_name(
            "gemini-3.0-pro-image",
            request=ChatCompletionRequest(model="gemini-3.0-pro-image", size="800x1000"),
            model_config=MODEL_CONFIG,
        )
        self.assertEqual(resolved, "gemini-3.0-pro-image-three-four")

        resolved_nb3 = resolve_model_name(
            "nano-banana-3",
            request=ChatCompletionRequest(model="nano-banana-3", size="800x1000"),
            model_config=MODEL_CONFIG,
        )
        self.assertEqual(resolved_nb3, "nano-banana-3-four-five")

    def test_test_page_supports_nano_banana_3_and_search(self):
        html = (Path(__file__).parents[1] / "static" / "test.html").read_text(encoding="utf-8")
        self.assertIn('norm.includes("nano-banana")', html)
        self.assertIn('"Nano Banana 3 图片"', html)
        self.assertIn('id="modelSearchInput"', html)
        self.assertIn("TEST_RATIO_ALIASES", html)


class UpsampleStrictFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_upsample_failure_raises_instead_of_returning_1k(self):
        flow_client = MagicMock()
        flow_client.generate_image = AsyncMock(
            return_value=(
                {
                    "media": [
                        {
                            "name": "media-123",
                            "image": {"generatedImage": {"fifeUrl": "https://img/1k.png"}},
                        }
                    ]
                },
                "sess-1",
                {},
            )
        )
        flow_client.upsample_image = AsyncMock(side_effect=RuntimeError("quota denied"))
        flow_client._get_retry_reason = MagicMock(return_value=None)

        handler = GenerationHandler.__new__(GenerationHandler)
        handler.flow_client = flow_client
        handler.token_manager = MagicMock()
        handler.token_manager.record_usage = AsyncMock()
        handler._update_request_log_progress = AsyncMock()
        handler._normalize_error_message = lambda e, max_length=120: str(e)[:max_length]

        token = types.SimpleNamespace(
            id=1,
            at="at-1",
            user_paygate_tier="PAYGATE_TIER_ONE",
            google_cookies="c=1",
            image_concurrency=-1,
        )
        model_cfg = {
            "type": "image",
            "model_name": "BELUGA_THINKING_MED",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
            "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
        }
        with self.assertRaisesRegex(RuntimeError, "图片放大到 4K 失败"):
            async for _ in handler._handle_image_generation(
                token=token,
                project_id="proj-1",
                model_config=model_cfg,
                prompt="test",
                images=None,
                stream=False,
                response_state={},
                generation_result={},
            ):
                pass


if __name__ == "__main__":
    unittest.main()
