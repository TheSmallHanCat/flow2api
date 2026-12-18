import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.config import config
from src.services.flow_client import FlowClient, _FlowClientBase
from src.services.flow_frontend import FlowFrontendMixin


PROJECT_ID = "01234567-89ab-cdef-0123-456789abcdef"
MEDIA_ID_1 = "11111111-1111-1111-1111-111111111111"
MEDIA_ID_2 = "22222222-2222-2222-2222-222222222222"
MEDIA_ID_3 = "33333333-3333-3333-3333-333333333333"

SIGNED_URL_1 = "https://flow-content.google/image/signed-1.png?sig=aaa"
SIGNED_URL_2 = "https://flow-content.google/image/signed-2.png?sig=bbb"
SIGNED_URL_3 = "https://flow-content.google/image/signed-3.png?sig=ccc"
LH3_ASB_URL_1 = "https://lh3.googleusercontent.com/asb/cap-token-1"
LH3_ASB_URL_2 = "https://lh3.googleusercontent.com/asb/cap-token-2"


class _FrontendOnlyClient(FlowFrontendMixin):
    pass


class Ogiz0bAs29sFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FlowClient(proxy_manager=None)

    async def test_inline_signed_url_succeeds_without_calling_get_media(self):
        self.client.get_media = AsyncMock()
        payload = [
            [
                [MEDIA_ID_1, None, [SIGNED_URL_1]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=7,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        self.client.get_media.assert_not_awaited()

    async def test_lh3_asb_payload_resolves_via_as29s_get_media(self):
        self.client._current_rpc = AsyncMock(
            return_value=[MEDIA_ID_1, PROJECT_ID, [SIGNED_URL_1]]
        )
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=9,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        self.client._current_rpc.assert_awaited_once_with(
            rpc_id="as29s",
            argument=[MEDIA_ID_1],
            google_cookies="OSID=dummy",
            token_id=9,
            project_id=PROJECT_ID,
            source_path=f"/project/{PROJECT_ID}/edit/{MEDIA_ID_1}",
        )

    async def test_multiple_all_lh3_asb_items_preserve_order_and_deduplicate(self):
        url_by_id = {
            MEDIA_ID_1: SIGNED_URL_1,
            MEDIA_ID_2: SIGNED_URL_2,
        }

        async def fake_get_media(
            at, media_name, *, google_cookies=None, token_id=None, project_id=None
        ):
            self.assertEqual(at, self.client.FRONTEND_ACCESS_TOKEN)
            self.assertEqual(google_cookies, "OSID=dummy")
            self.assertEqual(token_id, 11)
            self.assertEqual(project_id, PROJECT_ID)
            return {
                "name": media_name,
                "projectId": project_id,
                "video": {"fifeUrl": url_by_id[media_name]},
                "image": {"generatedImage": {"fifeUrl": url_by_id[media_name]}},
                "frontendRpc": "as29s",
            }

        self.client.get_media = AsyncMock(side_effect=fake_get_media)
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [LH3_ASB_URL_2]],
                [MEDIA_ID_1.upper(), None, [LH3_ASB_URL_1]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=11,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                },
                {
                    "name": MEDIA_ID_2,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_2}},
                },
            ],
        )
        self.assertEqual(
            [call.args[1] for call in self.client.get_media.await_args_list],
            [MEDIA_ID_1, MEDIA_ID_2],
        )

    async def test_mixed_inline_and_lh3_asb_preserves_order_and_skips_resolved(self):
        self.client.get_media = AsyncMock(
            side_effect=[
                {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}}},
                {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_3}}},
            ]
        )
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [SIGNED_URL_2]],
                [MEDIA_ID_3, None, [LH3_ASB_URL_2]],
                # Duplicate of an inline-resolved UUID with an lh3/asb entry should not trigger get_media
                [MEDIA_ID_2, None, [LH3_ASB_URL_1]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=12,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            [item["name"] for item in result["media"]],
            [MEDIA_ID_1, MEDIA_ID_2, MEDIA_ID_3],
        )
        self.assertEqual(
            [item["image"]["generatedImage"]["fifeUrl"] for item in result["media"]],
            [SIGNED_URL_1, SIGNED_URL_2, SIGNED_URL_3],
        )
        self.assertEqual(
            [call.args[1] for call in self.client.get_media.await_args_list],
            [MEDIA_ID_1, MEDIA_ID_3],
        )

    async def test_duplicate_lh3_then_inline_uses_inline_without_get_media(self):
        self.client.get_media = AsyncMock()
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_1, None, [SIGNED_URL_1]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=12,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        self.client.get_media.assert_not_awaited()

    async def test_non_uuid_payload_raises_without_calling_get_media(self):
        self.client.get_media = AsyncMock()
        payload = [
            [
                ["not-a-valid-uuid", None, [LH3_ASB_URL_1]],
            ]
        ]

        with self.assertRaisesRegex(
            RuntimeError, "Flow frontend image RPC returned no downloadable media"
        ):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )

        self.client.get_media.assert_not_awaited()

    async def test_empty_get_media_response_raises_runtime_error(self):
        self.client.get_media = AsyncMock(
            return_value={
                "name": MEDIA_ID_1,
                "projectId": PROJECT_ID,
                "video": {"fifeUrl": "", "generatedVideo": {"fifeUrl": ""}},
                "image": {"generatedImage": {"fifeUrl": ""}},
                "frontendRpc": "as29s",
            }
        )
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
            ]
        ]

        with self.assertRaisesRegex(
            RuntimeError, "Flow frontend image RPC returned no downloadable media"
        ):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )

        self.client.get_media.assert_awaited_once()

    async def test_frontend_mixin_without_get_media_raises_runtime_error(self):
        mixin_only = _FrontendOnlyClient()
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
            ]
        ]

        with self.assertRaisesRegex(
            RuntimeError, "Flow frontend image RPC returned no downloadable media"
        ):
            await mixin_only._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )

    async def test_mixed_payload_survives_partial_get_media_failure(self):
        self.client.get_media = AsyncMock(
            side_effect=RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=[5]")
        )
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [SIGNED_URL_2]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=5,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_2,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_2}},
                }
            ],
        )

    async def test_flow_current_generate_image_invokes_resolver_and_as29s(self):
        self.client._get_runtime_config = lambda: types.SimpleNamespace(
            flow_max_retries=1,
            flow_image_request_timeout=30,
        )
        self.client._frontend_cookie = AsyncMock(return_value="OSID=dummy")
        self.client._resolve_flow_frontend_cookie_storage = AsyncMock(
            return_value="OSID=dummy"
        )
        self.client._get_recaptcha_token = AsyncMock(return_value=("CAPTCHA", None))
        self.client._notify_browser_captcha_request_finished = AsyncMock()
        self.client._current_rpc = AsyncMock(
            side_effect=[
                [[[MEDIA_ID_1, None, [LH3_ASB_URL_1]]]],
                [MEDIA_ID_1, PROJECT_ID, [SIGNED_URL_1]],
            ]
        )

        with patch.object(
            type(config),
            "captcha_method",
            new_callable=PropertyMock,
            return_value="yescaptcha",
        ):
            result, _, trace = await self.client.generate_image(
                at="access",
                project_id=PROJECT_ID,
                prompt="a glass sphere",
                model_name="BELUGA",
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                token_id=42,
                google_cookies="OSID=dummy",
            )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        self.assertEqual(trace["final_success_attempt"], 1)
        self.assertEqual(
            [call.kwargs["rpc_id"] for call in self.client._current_rpc.await_args_list],
            ["ogiZ0b", "as29s"],
        )

    async def test_flow_client_base_generate_image_invokes_resolver(self):
        self.client._resolve_flow_frontend_cookie_storage = AsyncMock(
            return_value="OSID=dummy"
        )
        self.client._acquire_image_launch_gate = AsyncMock(return_value=(True, 0, 0))
        self.client._release_image_launch_gate = AsyncMock()
        self.client._get_recaptcha_token = AsyncMock(return_value=("CAPTCHA", None))
        self.client._notify_browser_captcha_request_finished = AsyncMock()
        self.client._call_flow_frontend_rpc = AsyncMock(
            return_value=[[[MEDIA_ID_1, None, [LH3_ASB_URL_1]]]]
        )
        self.client.get_media = AsyncMock(
            return_value={
                "name": MEDIA_ID_1,
                "projectId": PROJECT_ID,
                "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                "frontendRpc": "as29s",
            }
        )

        result, _, trace = await _FlowClientBase.generate_image(
            self.client,
            at="access",
            project_id=PROJECT_ID,
            prompt="a ceramic cup",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_SQUARE",
            token_id=77,
            google_cookies="OSID=dummy",
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        self.assertEqual(trace["final_success_attempt"], 1)
        self.client.get_media.assert_awaited_once_with(
            self.client.FRONTEND_ACCESS_TOKEN,
            MEDIA_ID_1,
            google_cookies="OSID=dummy",
            token_id=77,
            project_id=PROJECT_ID,
        )


if __name__ == "__main__":
    unittest.main()
