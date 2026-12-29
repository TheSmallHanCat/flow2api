import base64
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
    get_paygate_tier_label,
    get_paygate_tier_rank,
    get_required_paygate_tier_for_model,
    supports_model_for_tier,
)
from src.core.model_resolver import extract_generation_extras, resolve_model_name
from src.core.models import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiInlineData,
    GeminiPart,
    GenerationConfigParam,
    ImageConfig,
    ThinkingConfig,
)
from src.services.flow_client import FlowClient
from src.services.flow_frontend import FlowFrontendMixin
from src.services.generation_handler import MODEL_CONFIG, GenerationHandler


class DummyFrontendClient(FlowFrontendMixin):
    pass


class AccountTierUpgradeTests(unittest.TestCase):
    def test_tier_ranks_labels_and_model_requirements(self):
        self.assertEqual(get_paygate_tier_rank(PAYGATE_TIER_NOT_PAID), 0)
        self.assertEqual(get_paygate_tier_rank(PAYGATE_TIER_ONE), 1)
        self.assertEqual(get_paygate_tier_rank(PAYGATE_TIER_TWO), 2)
        self.assertEqual(get_paygate_tier_rank(PAYGATE_TIER_TIER1P5), 3)

        self.assertEqual(get_paygate_tier_label(PAYGATE_TIER_NOT_PAID), "Free")
        self.assertEqual(get_paygate_tier_label(PAYGATE_TIER_ONE), "Plus")
        self.assertEqual(get_paygate_tier_label(PAYGATE_TIER_TWO), "Ult")
        self.assertEqual(get_paygate_tier_label(PAYGATE_TIER_TIER1P5), "Ultra")

        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-3.1-flash-image-landscape-2k"),
            PAYGATE_TIER_NOT_PAID,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-3.1-flash-image-landscape-4k"),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-3.1-flash-image-landscape-8k"),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-flow-svg"),
            PAYGATE_TIER_ONE,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-flow-layers"),
            PAYGATE_TIER_ONE,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-flow-segments"),
            PAYGATE_TIER_NOT_PAID,
        )

        self.assertFalse(
            supports_model_for_tier(
                "gemini-3.1-flash-image-landscape-8k", PAYGATE_TIER_TWO
            )
        )
        self.assertTrue(
            supports_model_for_tier(
                "gemini-3.1-flash-image-landscape-8k", PAYGATE_TIER_TIER1P5
            )
        )
        self.assertFalse(
            supports_model_for_tier("gemini-flow-svg", PAYGATE_TIER_NOT_PAID)
        )
        self.assertTrue(supports_model_for_tier("gemini-flow-svg", PAYGATE_TIER_ONE))


class AspectRatioAndResolverTests(unittest.TestCase):
    EXPECTED_RATIOS = [
        ("1:1", "square", "IMAGE_ASPECT_RATIO_SQUARE", 1),
        ("9:16", "portrait", "IMAGE_ASPECT_RATIO_PORTRAIT", 2),
        ("16:9", "landscape", "IMAGE_ASPECT_RATIO_LANDSCAPE", 3),
        ("3:4", "three-four", "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR", 4),
        ("4:3", "four-three", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE", 5),
        ("2:3", "two-three", "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE", 6),
        ("3:2", "three-two", "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO", 7),
        ("4:5", "four-five", "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE", 8),
        ("5:4", "five-four", "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR", 9),
        ("21:9", "ultrawide", "IMAGE_ASPECT_RATIO_ULTRAWIDE", 10),
        ("1:4", "one-four", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR", 11),
        ("4:1", "four-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE", 12),
        ("1:8", "one-eight", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT", 13),
        ("8:1", "eight-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE", 14),
    ]

    def test_all_14_aspect_ratios_resolve_and_map_to_flow_enums(self):
        frontend = DummyFrontendClient()
        for ratio_text, suffix, enum_name, enum_val in self.EXPECTED_RATIOS:
            req = types.SimpleNamespace(
                generationConfig=GenerationConfigParam(
                    imageConfig=ImageConfig(aspectRatio=ratio_text, imageSize="8K")
                )
            )
            resolved = resolve_model_name(
                "gemini-3.1-flash-image", request=req, model_config=MODEL_CONFIG
            )
            expected_key = f"gemini-3.1-flash-image-{suffix}-8k"
            self.assertEqual(resolved, expected_key)
            self.assertEqual(MODEL_CONFIG[expected_key]["aspect_ratio"], enum_name)
            self.assertEqual(
                MODEL_CONFIG[expected_key]["upsample"], "UPSAMPLE_IMAGE_RESOLUTION_E"
            )
            self.assertEqual(
                frontend._map_frontend_image_aspect_ratio(enum_name), enum_val
            )
            self.assertEqual(
                frontend._map_frontend_image_aspect_ratio(ratio_text), enum_val
            )

    def test_thinking_models_aliases_and_svg_mime_resolution(self):
        req_svg = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="a geometric logo")])],
            generationConfig=GenerationConfigParam(responseMimeType="image/svg+xml"),
        )
        self.assertEqual(
            resolve_model_name(
                "gemini-3.1-flash-image", request=req_svg, model_config=MODEL_CONFIG
            ),
            "gemini-flow-svg",
        )

        req_think = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="chess board")])],
            generationConfig=GenerationConfigParam(
                imageConfig=ImageConfig(
                    aspectRatio="21:9",
                    imageSize="2k",
                    segmentEdits=[
                        {
                            "segments": [{"box": [10, 20, 300, 400], "label": "pawn"}],
                            "action": "remove",
                        }
                    ],
                ),
                thinkingConfig=ThinkingConfig(thinkingLevel="HIGH"),
            ),
        )
        extras = extract_generation_extras(req_think)
        self.assertEqual(extras["thinking_level"], "high")
        self.assertEqual(extras["aspect_ratio"], "ultrawide")
        self.assertEqual(extras["image_size"], "2k")
        self.assertEqual(len(extras["segment_edits"]), 1)

        resolved_think = resolve_model_name(
            "gemini-3.1-flash-image-thinking-high",
            request=req_think,
            model_config=MODEL_CONFIG,
        )
        self.assertEqual(
            resolved_think, "gemini-3.1-flash-image-thinking-high-ultrawide-2k"
        )
        self.assertEqual(
            MODEL_CONFIG[resolved_think]["model_name"], "BELUGA_THINKING_MED"
        )
        self.assertEqual(MODEL_CONFIG[resolved_think]["thinking_level"], "high")
        self.assertTrue(MODEL_CONFIG[resolved_think].get("native_2k"))

    def test_nano_banana_3_alias_resolution_default_and_thinking_overrides(self):
        # Default resolves to thinking-medium with native_2k enabled
        default_resolved = resolve_model_name(
            "nano-banana-3", model_config=MODEL_CONFIG
        )
        self.assertEqual(
            default_resolved, "gemini-3.1-flash-image-thinking-medium-landscape"
        )
        self.assertEqual(
            MODEL_CONFIG[default_resolved]["model_name"], "BELUGA_THINKING_MED"
        )
        self.assertEqual(MODEL_CONFIG[default_resolved]["thinking_level"], "medium")
        self.assertTrue(MODEL_CONFIG[default_resolved].get("native_2k"))

        # Aspect ratio + 2K without thinkingLevel keeps thinking-medium
        req_2k = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="sunset")])],
            generationConfig=GenerationConfigParam(
                imageConfig=ImageConfig(aspectRatio="21:9", imageSize="2K")
            ),
        )
        resolved_2k = resolve_model_name(
            "nano-banana-3", request=req_2k, model_config=MODEL_CONFIG
        )
        self.assertEqual(
            resolved_2k, "gemini-3.1-flash-image-thinking-medium-ultrawide-2k"
        )
        self.assertEqual(MODEL_CONFIG[resolved_2k]["model_name"], "BELUGA_THINKING_MED")
        self.assertEqual(MODEL_CONFIG[resolved_2k]["thinking_level"], "medium")
        self.assertTrue(MODEL_CONFIG[resolved_2k].get("native_2k"))

        # Explicit thinkingLevel overrides route to matching thinking family or BELUGA
        cases = [
            (
                "LOW",
                None,
                "gemini-3.1-flash-image-thinking-low-landscape",
                "BELUGA_THINKING_MED",
                "low",
                True,
            ),
            (
                "HIGH",
                "2K",
                "gemini-3.1-flash-image-thinking-high-landscape-2k",
                "BELUGA_THINKING_MED",
                "high",
                True,
            ),
            (
                "MINIMAL",
                None,
                "gemini-3.1-flash-image-landscape",
                "BELUGA",
                None,
                False,
            ),
        ]
        for level, size, expected_key, expected_model, expected_think, expected_native_2k in cases:
            with self.subTest(level=level, size=size):
                req = GeminiGenerateContentRequest(
                    contents=[GeminiContent(role="user", parts=[GeminiPart(text="cat")])],
                    generationConfig=GenerationConfigParam(
                        imageConfig=ImageConfig(imageSize=size) if size else None,
                        thinkingConfig=ThinkingConfig(thinkingLevel=level),
                    ),
                )
                resolved = resolve_model_name(
                    "nano-banana-3", request=req, model_config=MODEL_CONFIG
                )
                self.assertEqual(resolved, expected_key)
                self.assertEqual(MODEL_CONFIG[resolved]["model_name"], expected_model)
                self.assertEqual(MODEL_CONFIG[resolved].get("thinking_level"), expected_think)
                self.assertEqual(bool(MODEL_CONFIG[resolved].get("native_2k")), expected_native_2k)


class FrontendProtocolPayloadTests(unittest.TestCase):
    def test_image_argument_builder_defaults_thinking_segments_and_native_2k(self):
        frontend = DummyFrontendClient()

        # Default text-only remains len 14, with ref remains len 15 ([14] == 4)
        arg_text = frontend._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="hello",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_ULTRAWIDE",
            recaptcha_token="rc",
            session_id="SESS",
        )
        self.assertEqual(len(arg_text[1][0]), 14)
        self.assertEqual(arg_text[1][0][4], 10)

        arg_ref = frontend._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="hello",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="rc",
            session_id="SESS",
            image_inputs=[{"name": "ref-1"}],
        )
        self.assertEqual(len(arg_ref[1][0]), 15)
        self.assertEqual(arg_ref[1][0][2], [["ref-1", None, None, None, 1]])
        self.assertEqual(arg_ref[1][0][14], 4)

        # All 6 segment edits + source media + thinking_level + native 2K
        arg_full = frontend._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="edit objects",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="rc",
            session_id="SESS",
            image_inputs=[
                {"name": "src-media", "imageInputType": "IMAGE_INPUT_TYPE_SOURCE"},
                {"name": "ref-media", "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"},
            ],
            thinking_level="medium",
            segment_edits=[
                {
                    "segments": [{"box": [0.1, 0.2, 0.5, 0.6], "label": "sky", "priority": 1}],
                    "action": "prompt",
                    "prompt": "sunset clouds",
                },
                {"segments": [{"box": [10, 20, 30, 40], "label": "trash"}], "action": "remove"},
                {"segments": [{"box": [10, 20, 30, 40], "label": "cat"}], "action": "isolate"},
                {"segments": [{"box": [10, 20, 30, 40], "label": "logo"}], "action": "preserve"},
                {
                    "segments": [{"box": [10, 20, 30, 40], "label": "car"}],
                    "action": "color",
                    "color": "#ff0000",
                },
                {
                    "segments": [{"box": [10, 20, 30, 40], "label": "ball"}],
                    "action": "move",
                    "targetBox": [500, 600, 700, 800],
                    "rotation": 15.5,
                },
            ],
            image_resolution="2k",
        )
        req = arg_full[1][0]
        self.assertEqual(len(req), 18)
        self.assertEqual(
            req[2],
            [
                ["src-media", None, None, None, 2],
                ["ref-media", None, None, None, 1],
            ],
        )
        self.assertEqual(req[14], 3)  # medium
        self.assertEqual(req[17], 2)  # 2k native
        edits = req[15]
        self.assertEqual(len(edits), 6)
        self.assertEqual(edits[0][0], [[[100, 200, 500, 600], "sky", 1]])
        self.assertEqual(edits[0][1], [[[["sunset clouds"]]]])
        self.assertEqual(edits[1][2], [])
        self.assertEqual(edits[2][3], [])
        self.assertEqual(edits[3][4], [])
        self.assertEqual(edits[4][5], ["#ff0000"])
        self.assertEqual(edits[5][6], [[500, 600, 700, 800], 15.5])

    def test_reference_image_with_explicit_thinking_level_preserves_medium(self):
        frontend = DummyFrontendClient()
        arg = frontend._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="restyle portrait",
            model_name="BELUGA_THINKING_MED",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="rc",
            session_id="SESS",
            image_inputs=[{"name": "ref-1"}],
            thinking_level="medium",
        )
        req = arg[1][0]
        self.assertEqual(req[5], "BELUGA_THINKING_MED")
        self.assertEqual(req[2], [["ref-1", None, None, None, 1]])
        self.assertEqual(req[14], 3)  # medium preserved; not forced to 4 (high)


class FlowClientNewRpcsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FlowClient(None)
        self.client._get_runtime_config = lambda: types.SimpleNamespace(
            flow_max_retries=1,
            flow_image_request_timeout=30,
            upsample_timeout=30,
        )
        self.client._get_recaptcha_token = AsyncMock(return_value=("CAP", None))
        self.client._notify_browser_captcha_request_finished = AsyncMock()
        self.client._current_rpc = AsyncMock()

    async def test_8k_upsample_uses_async_lcey2c_and_polls_as29s(self):
        async_op = "11111111-1111-1111-1111-111111111111"
        proj = "22222222-2222-2222-2222-222222222222"
        self.client._current_rpc.side_effect = [
            [async_op],
            ["https://flow-content.google/image/8k.png", proj],
        ]
        with patch("asyncio.sleep", new=AsyncMock()):
            url = await self.client.upsample_image(
                "at",
                proj,
                "media-123",
                target_resolution="UPSAMPLE_IMAGE_RESOLUTION_E",
            )
        self.assertEqual(url, "https://flow-content.google/image/8k.png")
        first_call = self.client._current_rpc.call_args_list[0].kwargs
        second_call = self.client._current_rpc.call_args_list[1].kwargs
        self.assertEqual(first_call["rpc_id"], "LcEY2c")
        self.assertEqual(first_call["argument"][1], 3)
        self.assertEqual(second_call["rpc_id"], "as29s")

    async def test_segment_layers_and_svg_rpcs(self):
        proj = "22222222-2222-2222-2222-222222222222"
        self.client._current_rpc.side_effect = [
            [[[[None, 20, 300, 400], "fox", 1]]],
            [[["Background", None, "33333333-3333-3333-3333-333333333333"]]],
            ["https://flow-content.google/image/bg.png", proj],
            ["<svg><rect/></svg>", [["Layer 1", "image/svg+xml", None, "layer-id-1"]], None, None, None, None, None, "44444444-4444-4444-4444-444444444444"],
            ["44444444-4444-4444-4444-444444444444", None, "<svg><circle/></svg>", [["Layer A", "image/svg+xml", None, "layer-a"]]],
        ]

        seg = await self.client.segment_image("at", proj, "media-1")
        self.assertEqual(seg["frontendRpc"], "CsdYNb")
        self.assertEqual(seg["segments"][0]["label"], "fox")
        self.assertEqual(seg["segments"][0]["box"], [0, 20, 300, 400])

        layers = await self.client.decompose_image_layers("at", proj, "media-1", prompt="split fg/bg")
        self.assertEqual(layers["frontendRpc"], "b7qELb+as29s")
        self.assertEqual(layers["layers"][0]["name"], "Background")
        self.assertEqual(layers["layers"][0]["url"], "https://flow-content.google/image/bg.png")

        svg_gen = await self.client.generate_svg_layers(
            "at", proj, "vector cat", aspect_ratio="21:9", source_media_id="media-1"
        )
        self.assertEqual(svg_gen["frontendRpc"], "NY6MHc")
        self.assertIn("<svg>", svg_gen["svg"])
        self.assertEqual(svg_gen["mediaId"], "44444444-4444-4444-4444-444444444444")

        svg_get = await self.client.get_svg_layers("at", proj, "44444444-4444-4444-4444-444444444444")
        self.assertEqual(svg_get["frontendRpc"], "IeYTke")
        self.assertIn("<circle/>", svg_get["svg"])

    def test_normalize_frontend_segments_handles_null_bbox_coords_and_wrapping(self):
        # Double-wrapped with multiple null/float/bool coords and missing box
        double_wrapped = [
            [
                [[None, 20.8, None, 400], "fox", 1.0],
                [[None, None, None, None], "sky", None],
                [[True, 10, 50, 60], "flag", True],
                [None, "background", 2],
            ]
        ]
        normalized = FlowClient._normalize_frontend_segments_response(double_wrapped)
        self.assertEqual(normalized["frontendRpc"], "CsdYNb")
        self.assertEqual(
            normalized["segments"],
            [
                {"box": [0, 20, 0, 400], "label": "fox", "priority": 1},
                {"box": [0, 0, 0, 0], "label": "sky", "priority": None},
                {"box": [0, 10, 50, 60], "label": "flag", "priority": True},
                {"box": [], "label": "background", "priority": 2},
            ],
        )

        # Single-wrapped single segment whose first bbox coord is None must not be mis-unwrapped
        single_wrapped = [[[None, 20, 300, 400], "fox", 1]]
        normalized_single = FlowClient._normalize_frontend_segments_response(single_wrapped)
        self.assertEqual(
            normalized_single["segments"],
            [{"box": [0, 20, 300, 400], "label": "fox", "priority": 1}],
        )

        # Short boxes (0 < len(box) < 4) and empty boxes normalize coords consistently
        short_boxes = [
            [
                [[None, 20], "partial_null", 1],
                [[True, 10.6, "bad"], "partial_mixed", 2],
                [[float("nan"), 15], "partial_nan", None],
                [[], "empty_box", None],
            ]
        ]
        normalized_short = FlowClient._normalize_frontend_segments_response(short_boxes)
        self.assertEqual(
            normalized_short["segments"],
            [
                {"box": [0, 20], "label": "partial_null", "priority": 1},
                {"box": [0, 10, 0], "label": "partial_mixed", "priority": 2},
                {"box": [0, 15], "label": "partial_nan", "priority": None},
                {"box": [], "label": "empty_box", "priority": None},
            ],
        )


class Native2KHandlerFallbackTests(unittest.IsolatedAsyncioTestCase):
    def _make_handler(self, user_tier: str):
        token = types.SimpleNamespace(
            id=1,
            email="test@example.com",
            at="at-token",
            user_paygate_tier=user_tier,
            image_concurrency=-1,
            google_cookies="OSID=dummy",
        )
        flow_client = types.SimpleNamespace(
            clear_request_fingerprint=Mock(),
            prefill_remote_browser_pool=AsyncMock(),
            upload_image=AsyncMock(return_value="uploaded-media-1"),
            generate_image=AsyncMock(
                return_value=(
                    {
                        "media": [
                            {
                                "name": "gen-media-1",
                                "image": {
                                    "generatedImage": {
                                        "fifeUrl": "https://flow-content.google/image/gen.png"
                                    }
                                },
                            }
                        ]
                    },
                    "SESS-1",
                    {},
                )
            ),
            upsample_image=AsyncMock(
                return_value="https://flow-content.google/image/upsampled-2k.png"
            ),
            generate_svg_layers=AsyncMock(
                return_value={
                    "svg": "<svg><circle/></svg>",
                    "mediaId": "svg-media-1",
                    "layers": [],
                    "frontendRpc": "NY6MHc",
                }
            ),
            decompose_image_layers=AsyncMock(
                return_value={
                    "layers": [{"index": 0, "name": "bg", "mediaId": "m-bg"}],
                    "frontendRpc": "b7qELb",
                }
            ),
            segment_image=AsyncMock(
                return_value={
                    "segments": [{"box": [0, 0, 100, 100], "label": "dog", "priority": 1}],
                    "frontendRpc": "CsdYNb",
                }
            ),
        )
        token_manager = types.SimpleNamespace(
            ensure_valid_token=AsyncMock(return_value=token),
            ensure_project_exists=AsyncMock(return_value="proj-1"),
            record_usage=AsyncMock(),
            record_success=AsyncMock(),
            record_error=AsyncMock(),
        )
        load_balancer = types.SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
            clear_quota_cooldown=Mock(),
        )
        handler = GenerationHandler.__new__(GenerationHandler)
        handler.flow_client = flow_client
        handler.token_manager = token_manager
        handler.load_balancer = load_balancer
        handler.file_cache = types.SimpleNamespace(
            download_and_cache=AsyncMock(return_value="cached.png")
        )
        handler._log_request = AsyncMock(return_value=1)
        handler._update_request_log_progress = AsyncMock()
        handler._get_base_url = Mock(return_value="http://localhost:8000")
        handler.flow_client._get_retry_reason = Mock(return_value=None)
        return handler

    async def test_plus_tier_uses_native_2k_without_sprcad(self):
        handler = self._make_handler(PAYGATE_TIER_ONE)
        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-thinking-medium-landscape-2k",
                "a mountain",
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(
            handler.flow_client.generate_image.call_args.kwargs.get("image_resolution"),
            "2k",
        )
        self.assertEqual(
            handler.flow_client.generate_image.call_args.kwargs.get("thinking_level"),
            "medium",
        )
        handler.flow_client.upsample_image.assert_not_awaited()

    async def test_pending_upsample_polls_until_image_is_ready(self):
        client = FlowClient(None)
        url = "https://example.invalid/result.png"
        client.get_media = AsyncMock(side_effect=[
            {}, {"image": {"generatedImage": {"fifeUrl": url}}},
        ])
        result = await client._poll_async_image_media(
            project_id="project", media_id="image", poll_interval=0
        )
        self.assertEqual(result, url)
        self.assertEqual(client.get_media.await_count, 2)

    async def test_accepted_image_without_media_does_not_trigger_2k_fallback(self):
        handler = self._make_handler(PAYGATE_TIER_ONE)
        client = FlowClient(None)
        client._frontend_cookie = AsyncMock(return_value="dummy")
        client._resolve_flow_frontend_cookie_storage = AsyncMock(return_value="dummy")
        client._get_recaptcha_token = AsyncMock(return_value=("dummy", None))
        client._notify_browser_captcha_request_finished = AsyncMock()
        client._current_rpc = AsyncMock(return_value=[[]])
        handler.flow_client.generate_image.side_effect = client.generate_image

        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-thinking-medium-landscape-2k", "a mountain", stream=False
            )
        ]

        self.assertIn("no downloadable media", json.loads(chunks[-1])["error"]["message"])
        handler.flow_client.generate_image.assert_awaited_once()
        self.assertEqual(
            handler.flow_client.generate_image.await_args.kwargs.get("image_resolution"),
            "2k",
        )
        client._current_rpc.assert_awaited_once()
        self.assertEqual(client._current_rpc.await_args.kwargs["rpc_id"], "ogiZ0b")
        handler.flow_client.upsample_image.assert_not_awaited()
        handler.token_manager.record_error.assert_not_awaited()

    async def test_non_nb3_2k_skips_native_2k_and_uses_sprcad(self):
        non_nb3_cases = [
            ("gemini-3.1-flash-image-landscape-2k", "BELUGA"),
            ("gemini-3.1-flash-lite-image-landscape-2k", "HARBOR_SEAL"),
            ("gemini-3.0-pro-image-landscape-2k", "GEM_PIX_2"),
        ]
        for model_key, expected_upstream in non_nb3_cases:
            with self.subTest(model=model_key, upstream=expected_upstream):
                self.assertEqual(MODEL_CONFIG[model_key]["model_name"], expected_upstream)
                self.assertFalse(bool(MODEL_CONFIG[model_key].get("native_2k")))
                handler = self._make_handler(PAYGATE_TIER_ONE)
                chunks = [
                    chunk
                    async for chunk in handler.handle_generation(
                        model_key,
                        "a mountain",
                        stream=False,
                    )
                ]
                self.assertEqual(len(chunks), 1)
                self.assertEqual(
                    handler.flow_client.generate_image.call_args.kwargs.get("model_name"),
                    expected_upstream,
                )
                self.assertIsNone(
                    handler.flow_client.generate_image.call_args.kwargs.get("image_resolution")
                )
                handler.flow_client.upsample_image.assert_awaited_once()
                self.assertEqual(
                    handler.flow_client.upsample_image.call_args.kwargs.get("target_resolution"),
                    "UPSAMPLE_IMAGE_RESOLUTION_2K",
                )

    async def test_thinking_low_and_high_default_propagation_and_explicit_override(self):
        # thinking-low propagates default thinking_level="low"
        handler_low = self._make_handler(PAYGATE_TIER_ONE)
        _ = [
            chunk
            async for chunk in handler_low.handle_generation(
                "gemini-3.1-flash-image-thinking-low-landscape",
                "a lighthouse",
                stream=False,
            )
        ]
        low_kwargs = handler_low.flow_client.generate_image.call_args.kwargs
        self.assertEqual(low_kwargs["model_name"], "BELUGA_THINKING_MED")
        self.assertEqual(low_kwargs.get("thinking_level"), "low")

        # thinking-high 2K propagates default thinking_level="high" and uses native 2K
        handler_high = self._make_handler(PAYGATE_TIER_ONE)
        _ = [
            chunk
            async for chunk in handler_high.handle_generation(
                "gemini-3.1-flash-image-thinking-high-landscape-2k",
                "a lighthouse",
                stream=False,
            )
        ]
        high_kwargs = handler_high.flow_client.generate_image.call_args.kwargs
        self.assertEqual(high_kwargs["model_name"], "BELUGA_THINKING_MED")
        self.assertEqual(high_kwargs.get("thinking_level"), "high")
        self.assertEqual(high_kwargs.get("image_resolution"), "2k")
        handler_high.flow_client.upsample_image.assert_not_awaited()

        # Explicit thinkingConfig.thinkingLevel overrides the model default
        override_req = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="a lighthouse")])],
            generationConfig=GenerationConfigParam(
                thinkingConfig=ThinkingConfig(thinkingLevel="HIGH")
            ),
        )
        override_level = extract_generation_extras(override_req)["thinking_level"]
        self.assertEqual(override_level, "high")

        handler_override = self._make_handler(PAYGATE_TIER_ONE)
        _ = [
            chunk
            async for chunk in handler_override.handle_generation(
                "gemini-3.1-flash-image-thinking-low-landscape",
                "a lighthouse",
                stream=False,
                thinking_level=override_level,
            )
        ]
        override_kwargs = handler_override.flow_client.generate_image.call_args.kwargs
        self.assertEqual(override_kwargs["model_name"], "BELUGA_THINKING_MED")
        self.assertEqual(override_kwargs.get("thinking_level"), "high")

    async def test_nb3_with_reference_images_preserves_medium_thinking_level(self):
        frontend = DummyFrontendClient()
        for model_key in (
            "nano-banana-3",
            "gemini-3.1-flash-image-thinking-medium-landscape",
        ):
            with self.subTest(model=model_key):
                handler = self._make_handler(PAYGATE_TIER_ONE)
                _ = [
                    chunk
                    async for chunk in handler.handle_generation(
                        model_key,
                        "restyle as watercolor",
                        images=[b"\x89PNG\r\n\x1a\nfake"],
                        stream=False,
                    )
                ]
                gen_kwargs = handler.flow_client.generate_image.call_args.kwargs
                self.assertEqual(gen_kwargs["model_name"], "BELUGA_THINKING_MED")
                self.assertEqual(gen_kwargs.get("thinking_level"), "medium")
                self.assertEqual(len(gen_kwargs["image_inputs"]), 1)

                # Feed captured kwargs into FlowFrontendMixin to confirm thinking_enum stays 3 (not forced to 4)
                arg = frontend._build_frontend_image_generation_argument(
                    project_id="proj-1",
                    prompt="restyle as watercolor",
                    model_name=gen_kwargs["model_name"],
                    aspect_ratio=gen_kwargs["aspect_ratio"],
                    recaptcha_token="rc",
                    session_id="SESS",
                    image_inputs=gen_kwargs["image_inputs"],
                    thinking_level=gen_kwargs.get("thinking_level"),
                )
                self.assertEqual(arg[1][0][14], 3)

    async def test_native_2k_policy_refusal_is_final(self):
        for message in (
            "PUBLIC_ERROR_UNSAFE_GENERATION",
            "HTTP 403: PUBLIC_ERROR_CHILD_SAFETY",
        ):
            with self.subTest(message=message):
                handler = self._make_handler(PAYGATE_TIER_ONE)
                client = FlowClient(None)
                client._frontend_cookie = AsyncMock(return_value="dummy")
                client._resolve_flow_frontend_cookie_storage = AsyncMock(return_value="dummy")
                client._get_recaptcha_token = AsyncMock(return_value=("dummy", None))
                client._notify_browser_captcha_request_finished = AsyncMock()
                client._notify_browser_captcha_error = AsyncMock()
                client._current_rpc = AsyncMock(side_effect=RuntimeError(message))
                handler.flow_client.generate_image.side_effect = client.generate_image
                chunks = [
                    chunk async for chunk in handler.handle_generation(
                        "gemini-3.1-flash-image-thinking-medium-landscape-2k",
                        "a mountain",
                        stream=False,
                    )
                ]
                error = json.loads(chunks[-1])["error"]
                self.assertEqual(error["status_code"], 400)
                self.assertEqual(error["code"], "content_policy_violation")
                client._current_rpc.assert_awaited_once()
                handler.flow_client.generate_image.assert_awaited_once()
                self.assertEqual(handler.flow_client.generate_image.await_args.kwargs["image_resolution"], "2k")
                handler.flow_client.upsample_image.assert_not_awaited()
                handler.token_manager.record_error.assert_not_awaited()
                self.assertEqual(handler._log_request.await_args.args[4], 400)

    async def test_plus_tier_falls_back_to_sprcad_2k_when_native_2k_fails(self):
        handler = self._make_handler(PAYGATE_TIER_ONE)
        handler.flow_client.generate_image = AsyncMock(
            side_effect=[
                RuntimeError("Flow frontend RPC rejected: code=[3]"),
                (
                    {
                        "media": [
                            {
                                "name": "gen-media-1",
                                "image": {
                                    "generatedImage": {
                                        "fifeUrl": "https://flow-content.google/image/1k.png"
                                    }
                                },
                            }
                        ]
                    },
                    "SESS-1",
                    {},
                ),
            ]
        )
        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-thinking-medium-landscape-2k",
                "a mountain",
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(handler.flow_client.generate_image.await_count, 2)
        handler.flow_client.upsample_image.assert_awaited_once()
        payload = json.loads(chunks[0])
        self.assertIn(
            "https://flow-content.google/image/upsampled-2k.png",
            payload["choices"][0]["message"]["content"],
        )

    async def test_free_tier_uses_sprcad_2k_directly(self):
        handler = self._make_handler(PAYGATE_TIER_NOT_PAID)
        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-landscape-2k",
                "a lake",
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertNotIn(
            "image_resolution", handler.flow_client.generate_image.call_args.kwargs
        )
        handler.flow_client.upsample_image.assert_awaited_once()

    async def test_handler_dispatches_svg_layers_segments_and_segment_edits(self):
        handler = self._make_handler(PAYGATE_TIER_ONE)

        # SVG
        svg_chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-flow-svg",
                "a geometric wave",
                stream=False,
                aspect_ratio_override="ultrawide",
            )
        ]
        self.assertIn("data:image/svg+xml;base64,", svg_chunks[0])
        handler.flow_client.generate_svg_layers.assert_awaited_once()

        # Layers
        layer_chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-flow-layers",
                "split foreground",
                images=[b"\x89PNG\r\n\x1a\nfake"],
                stream=False,
            )
        ]
        self.assertIn("b7qELb", layer_chunks[0])
        handler.flow_client.decompose_image_layers.assert_awaited_once()

        # Segments
        seg_chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-flow-segments",
                "",
                images=[b"\x89PNG\r\n\x1a\nfake"],
                stream=False,
            )
        ]
        self.assertIn("CsdYNb", seg_chunks[0])
        handler.flow_client.segment_image.assert_awaited_once()

        # Image with segment_edits + thinking_level sets SOURCE imageInputType
        _ = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-landscape",
                "make cat blue",
                images=[b"\x89PNG\r\n\x1a\nfake"],
                stream=False,
                thinking_level="low",
                segment_edits=[
                    {"segments": [{"box": [10, 10, 200, 200], "label": "cat"}], "action": "color", "color": "blue"}
                ],
            )
        ]
        gen_kwargs = handler.flow_client.generate_image.call_args.kwargs
        self.assertEqual(gen_kwargs["thinking_level"], "low")
        self.assertEqual(gen_kwargs["image_inputs"][0]["imageInputType"], "IMAGE_INPUT_TYPE_SOURCE")


class OfficialGeminiAndRestRouteTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from src.api import routes
        from src.core.auth import verify_api_key_flexible

        self.routes = routes
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "test-key"
        self.client = TestClient(app)

    def test_models_generate_content_svg_layers_segments_and_extras(self):
        captured_calls = []

        class FakeHandler:
            def __init__(self):
                self._log_request = AsyncMock()
                self.token = types.SimpleNamespace(
                    id=5,
                    at="at",
                    user_paygate_tier=PAYGATE_TIER_TIER1P5,
                    google_cookies="OSID=x",
                )
                self.flow_client = types.SimpleNamespace(
                    upload_image=AsyncMock(return_value="uploaded-id"),
                    segment_image=AsyncMock(
                        return_value={"segments": [{"box": [1, 2, 3, 4], "label": "cat", "priority": 1}], "frontendRpc": "CsdYNb"}
                    ),
                    decompose_image_layers=AsyncMock(
                        return_value={"layers": [{"index": 0, "name": "fg", "mediaId": "m1"}], "frontendRpc": "b7qELb"}
                    ),
                    generate_svg_layers=AsyncMock(
                        return_value={"svg": "<svg><rect/></svg>", "mediaId": "svg-1", "layers": [], "frontendRpc": "NY6MHc"}
                    ),
                    get_svg_layers=AsyncMock(
                        return_value={"svg": "<svg><circle/></svg>", "mediaId": "svg-1", "layers": [], "frontendRpc": "IeYTke"}
                    ),
                    upsample_image=AsyncMock(return_value="https://flow-content.google/image/8k.png"),
                )
                self.load_balancer = types.SimpleNamespace(
                    select_token=AsyncMock(return_value=self.token),
                    is_token_quota_exhausted=Mock(return_value=False),
                )
                self.token_manager = types.SimpleNamespace(
                    ensure_valid_token=AsyncMock(return_value=self.token),
                    ensure_project_exists=AsyncMock(return_value="proj-1"),
                )

            async def handle_generation(self, **kwargs):
                captured_calls.append(kwargs)
                model = kwargs["model"]
                if model == "gemini-flow-svg":
                    b64 = base64.b64encode(b"<svg><rect/></svg>").decode("ascii")
                    content = f"![Generated Image](data:image/svg+xml;base64,{b64})"
                elif model in {"gemini-flow-layers", "gemini-flow-segments"}:
                    content = json.dumps({"ok": model})
                else:
                    content = "![Generated Image](https://example.com/out.png)"
                yield json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "flow2api",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    }
                )

        fake_handler = FakeHandler()
        with patch.object(self.routes, "generation_handler", fake_handler), patch.object(
            self.routes, "retrieve_image_data", new=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake")
        ):
            # 1. Official /models/xxx:generateContent with 21:9, 8K, thinking, segmentEdits
            resp = self.client.post(
                "/models/gemini-3.1-flash-image:generateContent",
                json={
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"text": "paint the cat gold"},
                                {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"img").decode("ascii")}},
                            ],
                        }
                    ],
                    "generationConfig": {
                        "imageConfig": {
                            "aspectRatio": "21:9",
                            "imageSize": "8K",
                            "segmentEdits": [
                                {"segments": [{"box": [10, 20, 300, 400], "label": "cat"}], "action": "color", "color": "#ffd700"}
                            ],
                        },
                        "thinkingConfig": {"thinkingLevel": "HIGH"},
                    },
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                captured_calls[-1]["model"], "gemini-3.1-flash-image-ultrawide-8k"
            )
            self.assertEqual(captured_calls[-1]["thinking_level"], "high")
            self.assertEqual(len(captured_calls[-1]["segment_edits"]), 1)
            self.assertEqual(resp.json()["modelVersion"], "gemini-3.1-flash-image-ultrawide-8k")

            # 2. Official /v1beta/models/xxx:generateContent with responseMimeType=image/svg+xml
            resp_svg = self.client.post(
                "/v1beta/models/gemini-3.1-flash-image:generateContent",
                json={
                    "contents": [{"role": "user", "parts": [{"text": "minimalist bird"}]}],
                    "generationConfig": {
                        "responseMimeType": "image/svg+xml",
                        "imageConfig": {"aspectRatio": "16:9"},
                    },
                },
            )
            self.assertEqual(resp_svg.status_code, 200)
            self.assertEqual(captured_calls[-1]["model"], "gemini-flow-svg")
            self.assertEqual(captured_calls[-1]["aspect_ratio_override"], "landscape")
            part0 = resp_svg.json()["candidates"][0]["content"]["parts"][0]
            self.assertEqual(part0["inlineData"]["mimeType"], "image/svg+xml")

            # 3. Official /models/gemini-flow-segments:generateContent allows empty prompt
            resp_seg = self.client.post(
                "/models/gemini-flow-segments:generateContent",
                json={
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"img").decode("ascii")}}
                            ],
                        }
                    ]
                },
            )
            self.assertEqual(resp_seg.status_code, 200)
            self.assertIn("gemini-flow-segments", resp_seg.json()["candidates"][0]["content"]["parts"][0]["text"])

            # 4. Dedicated REST tool endpoints
            r1 = self.client.post("/v1/flow/images/segments", json={"mediaId": "m-1"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["segments"][0]["label"], "cat")

            r2 = self.client.post("/v1/flow/images/decompose-layers", json={"mediaId": "m-1", "prompt": "split"})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["layers"][0]["name"], "fg")

            r3 = self.client.post("/v1/flow/images/svg", json={"prompt": "cat", "aspectRatio": "21:9"})
            self.assertEqual(r3.status_code, 200)
            self.assertIn("<svg>", r3.json()["svg"])

            r4 = self.client.get("/v1/flow/images/svg/svg-1")
            self.assertEqual(r4.status_code, 200)
            self.assertIn("<circle/>", r4.json()["svg"])

            r5 = self.client.post("/v1/flow/images/upsample", json={"mediaId": "m-1", "resolution": "8K"})
            self.assertEqual(r5.status_code, 200)
            self.assertEqual(r5.json()["resolution"], "UPSAMPLE_IMAGE_RESOLUTION_E")

    def test_flow_image_tool_rpc_error_http_status_mapping(self):
        from fastapi import HTTPException

        token = types.SimpleNamespace(
            id=5,
            at="at",
            user_paygate_tier=PAYGATE_TIER_TIER1P5,
            google_cookies="OSID=x",
        )
        flow_client = types.SimpleNamespace(
            upload_image=AsyncMock(return_value="uploaded-id"),
            segment_image=AsyncMock(),
            decompose_image_layers=AsyncMock(),
            generate_svg_layers=AsyncMock(),
            get_svg_layers=AsyncMock(),
            upsample_image=AsyncMock(),
        )
        fake_handler = types.SimpleNamespace(
            _log_request=AsyncMock(),
            flow_client=flow_client,
            load_balancer=types.SimpleNamespace(
                select_token=AsyncMock(return_value=token),
                is_token_quota_exhausted=Mock(return_value=False),
            ),
            token_manager=types.SimpleNamespace(
                ensure_valid_token=AsyncMock(return_value=token),
                ensure_project_exists=AsyncMock(return_value="proj-1"),
            ),
        )

        with patch.object(self.routes, "generation_handler", fake_handler):
            # FLOW_SDK_REQUIRED -> 422 on SVG generation and fetch
            flow_client.generate_svg_layers.side_effect = RuntimeError(
                "Flow frontend RPC rejected: rpc=NY6MHc, error=FLOW_SDK_REQUIRED"
            )
            r_svg_gen = self.client.post("/v1/flow/images/svg", json={"prompt": "cat"})
            self.assertEqual(r_svg_gen.status_code, 422)
            self.assertIn("FLOW_SDK_REQUIRED", r_svg_gen.json()["detail"])

            flow_client.get_svg_layers.side_effect = RuntimeError(
                "Flow frontend RPC rejected: rpc=IeYTke, error=FLOW_SDK_REQUIRED"
            )
            r_svg_get = self.client.get("/v1/flow/images/svg/svg-1")
            self.assertEqual(r_svg_get.status_code, 422)
            self.assertIn("FLOW_SDK_REQUIRED", r_svg_get.json()["detail"])

            # MODEL_REQUIREMENT_MISMATCH -> 422 on upsample
            flow_client.upsample_image.side_effect = RuntimeError(
                "Flow frontend RPC rejected: rpc=SPrCad, error=MODEL_REQUIREMENT_MISMATCH"
            )
            r_up = self.client.post(
                "/v1/flow/images/upsample", json={"mediaId": "m-1", "resolution": "2K"}
            )
            self.assertEqual(r_up.status_code, 422)
            self.assertIn("MODEL_REQUIREMENT_MISMATCH", r_up.json()["detail"])

            # INVALID_ARGUMENT / code=[3, ...] / code=[3] / scalar code=3 -> 400
            for err_msg in (
                "Flow frontend RPC rejected: rpc=CsdYNb, error=INVALID_ARGUMENT",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=[3, 'bad media']",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=[3]",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=3",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=3, extra",
            ):
                flow_client.segment_image.side_effect = RuntimeError(err_msg)
                resp = self.client.post("/v1/flow/images/segments", json={"mediaId": "m-1"})
                self.assertEqual(resp.status_code, 400, msg=err_msg)
                self.assertEqual(resp.json()["detail"], err_msg)

            # PERMISSION_DENIED / code=[7, ...] / code=[7] / scalar code=7 -> 403
            for err_msg in (
                "Flow frontend RPC rejected: rpc=b7qELb, error=PERMISSION_DENIED",
                "Flow frontend RPC rejected: rpc=b7qELb, code=[7, 'forbidden']",
                "Flow frontend RPC rejected: rpc=b7qELb, code=[7]",
                "Flow frontend RPC rejected: rpc=b7qELb, code=7",
                "Flow frontend RPC rejected: rpc=b7qELb, code=7, extra",
            ):
                flow_client.decompose_image_layers.side_effect = RuntimeError(err_msg)
                resp = self.client.post(
                    "/v1/flow/images/decompose-layers", json={"mediaId": "m-1"}
                )
                self.assertEqual(resp.status_code, 403, msg=err_msg)
                self.assertEqual(resp.json()["detail"], err_msg)

            # Non-matching multi-digit codes (code=30/70, code=[30]/[70]) and generic code=[13] -> 502
            for err_msg in (
                "Flow frontend RPC rejected: rpc=CsdYNb, code=[13]",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=30",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=[30]",
                "Flow frontend RPC rejected: rpc=CsdYNb, code=[30, 'other']",
                "Flow frontend RPC rejected: rpc=b7qELb, code=70",
                "Flow frontend RPC rejected: rpc=b7qELb, code=[70]",
                "Flow frontend RPC rejected: rpc=b7qELb, code=[70, 'other']",
            ):
                flow_client.segment_image.side_effect = RuntimeError(err_msg)
                r_502 = self.client.post("/v1/flow/images/segments", json={"mediaId": "m-1"})
                self.assertEqual(r_502.status_code, 502, msg=err_msg)
                self.assertEqual(r_502.json()["detail"], err_msg)

            # Existing HTTPException passes through unchanged
            flow_client.segment_image.side_effect = HTTPException(
                status_code=429, detail="rate limited"
            )
            r_429 = self.client.post("/v1/flow/images/segments", json={"mediaId": "m-1"})
            self.assertEqual(r_429.status_code, 429)
            self.assertEqual(r_429.json()["detail"], "rate limited")

            # Upload RPC failure in _prepare_flow_image_tool_context is also mapped cleanly
            flow_client.upload_image.side_effect = RuntimeError(
                "Flow frontend RPC rejected: rpc=upload, error=INVALID_ARGUMENT"
            )
            data_url = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
            r_upload = self.client.post("/v1/flow/images/segments", json={"image": data_url})
            self.assertEqual(r_upload.status_code, 400)
            self.assertIn("INVALID_ARGUMENT", r_upload.json()["detail"])


class Omni360pTests(unittest.TestCase):
    def _request(self, **image_config):
        return types.SimpleNamespace(
            generationConfig=GenerationConfigParam(imageConfig=ImageConfig(**image_config))
        )

    def test_360p_variants_use_360p_upstream_keys(self):
        for seconds in (3, 10, 15):
            for orientation in ("landscape", "portrait"):
                cfg = MODEL_CONFIG[f"omni-1.2-flash-{seconds}s-{orientation}-360p"]
                self.assertEqual(cfg["model_key"], f"macaron_cookie_t2v_{seconds}s_360p")
                self.assertEqual(
                    cfg["reference_model_key"], f"macaron_cookie_r2v_{seconds}s_360p"
                )
        for seconds in (3, 10):
            cfg = MODEL_CONFIG[f"omni-1.2-flash-extend-{seconds}s-portrait-360p"]
            self.assertEqual(cfg["model_key"], f"macaron_cookie_extend_{seconds}s_360p")
        self.assertFalse(MODEL_CONFIG["omni-1.2-flash-8s-landscape-360p"]["listed"])

    def test_canonical_omni_selects_360p_only_when_requested(self):
        cases = [
            ("omni-1.2-flash", {"aspectRatio": "9:16", "imageSize": "360p"},
             "omni-1.2-flash-8s-portrait-360p"),
            ("omni-1.2-flash", {"aspectRatio": "16:9"}, "omni-1.2-flash-8s-landscape"),
            ("omni-1.2-flash-extend", {"imageSize": "360P"},
             "omni-1.2-flash-extend-8s-landscape-360p"),
        ]
        for model, image_config, expected in cases:
            resolved = resolve_model_name(
                model, request=self._request(**image_config), model_config=MODEL_CONFIG
            )
            self.assertEqual(resolved, expected)

