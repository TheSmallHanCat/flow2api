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


class _TwoArgGetMediaClient(FlowFrontendMixin):
    def __init__(self, resolved_url: str):
        self.resolved_url = resolved_url
        self.calls = []

    async def get_media(self, at: str, media_name: str) -> dict:
        self.calls.append((at, media_name))
        return {"image": {"generatedImage": {"fifeUrl": self.resolved_url}}}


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
        as29s_kwargs = self.client._current_rpc.await_args_list[1].kwargs
        self.assertEqual(as29s_kwargs["argument"], [MEDIA_ID_1])
        self.assertEqual(as29s_kwargs["google_cookies"], "OSID=dummy")
        self.assertEqual(as29s_kwargs["token_id"], 42)
        self.assertEqual(as29s_kwargs["project_id"], PROJECT_ID)
        self.assertEqual(
            as29s_kwargs["source_path"], f"/project/{PROJECT_ID}/edit/{MEDIA_ID_1}"
        )

    async def test_flow_current_generate_image_forwards_resolved_cookie_storage_when_cookies_none(
        self,
    ):
        self.client._get_runtime_config = lambda: types.SimpleNamespace(
            flow_max_retries=1,
            flow_image_request_timeout=30,
        )
        self.client._frontend_cookie = AsyncMock(return_value="SID=db; OSID=db")
        self.client._resolve_flow_frontend_cookie_storage = AsyncMock(
            return_value="SID=db; OSID=db"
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
            result, _, _ = await self.client.generate_image(
                at="access",
                project_id=PROJECT_ID,
                prompt="a glass sphere",
                model_name="BELUGA",
                aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
                token_id=42,
                google_cookies=None,
            )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        as29s_kwargs = self.client._current_rpc.await_args_list[1].kwargs
        self.assertEqual(as29s_kwargs["rpc_id"], "as29s")
        self.assertEqual(as29s_kwargs["argument"], [MEDIA_ID_1])
        self.assertEqual(as29s_kwargs["google_cookies"], "SID=db; OSID=db")
        self.assertEqual(as29s_kwargs["token_id"], 42)
        self.assertEqual(as29s_kwargs["project_id"], PROJECT_ID)
        self.assertEqual(
            as29s_kwargs["source_path"], f"/project/{PROJECT_ID}/edit/{MEDIA_ID_1}"
        )

    async def test_mixed_payload_propagates_auth_error_immediately(self):
        self.client.get_media = AsyncMock(
            side_effect=[
                RuntimeError(
                    "Flow 登录认证失败：Google Cookie 已失效、不完整，或来自不同账号 "
                    "(rpc=as29s, code=401)"
                ),
                {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_3}}},
            ]
        )
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [SIGNED_URL_2]],
                [MEDIA_ID_3, None, [LH3_ASB_URL_2]],
            ]
        ]

        with self.assertRaisesRegex(RuntimeError, r"code=401"):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )

        self.client.get_media.assert_awaited_once()

    async def test_all_lh3_asb_get_media_error_propagates_and_auth_error_not_shadowed(
        self,
    ):
        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [LH3_ASB_URL_2]],
            ]
        ]

        # Auth error first must propagate immediately without being shadowed by a later 500
        self.client.get_media = AsyncMock(
            side_effect=[
                RuntimeError(
                    "Flow 登录认证失败：Google Cookie 已失效、不完整，或来自不同账号 "
                    "(rpc=as29s, code=401)"
                ),
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=500"),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, r"code=401"):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )
        self.client.get_media.assert_awaited_once()

        # Non-auth error first followed by auth error must propagate auth error
        self.client.get_media = AsyncMock(
            side_effect=[
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=500"),
                RuntimeError("UNAUTHENTICATED: session expired"),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, r"UNAUTHENTICATED"):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )
        self.assertEqual(self.client.get_media.await_count, 2)

        # All non-auth errors propagate the failure instead of silent empty success
        self.client.get_media = AsyncMock(
            side_effect=[
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=[5]"),
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=500"),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, r"code=500"):
            await self.client._resolve_frontend_image_generation_response(
                payload,
                google_cookies="OSID=dummy",
                token_id=5,
                project_id=PROJECT_ID,
            )

    def test_extract_resolved_image_url_branches(self):
        self.assertEqual(FlowFrontendMixin._extract_resolved_image_url(None), "")
        self.assertEqual(FlowFrontendMixin._extract_resolved_image_url(SIGNED_URL_1), "")
        self.assertEqual(FlowFrontendMixin._extract_resolved_image_url([SIGNED_URL_1]), "")
        self.assertEqual(
            FlowFrontendMixin._extract_resolved_image_url(
                {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}}}
            ),
            SIGNED_URL_1,
        )
        self.assertEqual(
            FlowFrontendMixin._extract_resolved_image_url(
                {"image": {"fifeUrl": SIGNED_URL_2}}
            ),
            SIGNED_URL_2,
        )
        self.assertEqual(
            FlowFrontendMixin._extract_resolved_image_url({"fifeUrl": SIGNED_URL_3}),
            SIGNED_URL_3,
        )
        self.assertEqual(
            FlowFrontendMixin._extract_resolved_image_url(
                {"payload": ["meta", [SIGNED_URL_1]]}
            ),
            SIGNED_URL_1,
        )
        self.assertEqual(
            FlowFrontendMixin._extract_resolved_image_url(
                {"payload": [LH3_ASB_URL_1]}
            ),
            "",
        )

    async def test_media_id_normalization_path_prefixed_uuid_and_case_sensitive_non_uuid(
        self,
    ):
        self.client.get_media = AsyncMock(
            return_value={"image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}}}
        )
        payload = [
            [
                [f"projects/{PROJECT_ID}/media/{MEDIA_ID_1}/", None, [LH3_ASB_URL_1]],
                [MEDIA_ID_1.upper(), None, [LH3_ASB_URL_2]],
                ["OpaqueMediaA", None, [SIGNED_URL_2]],
                ["opaquemediaa", None, [SIGNED_URL_3]],
            ]
        ]

        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=7,
            project_id=PROJECT_ID,
        )

        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            [item["name"] for item in result["media"]],
            [MEDIA_ID_1, "OpaqueMediaA", "opaquemediaa"],
        )
        self.assertEqual(
            [item["image"]["generatedImage"]["fifeUrl"] for item in result["media"]],
            [SIGNED_URL_1, SIGNED_URL_2, SIGNED_URL_3],
        )
        self.client.get_media.assert_awaited_once_with(
            self.client.FRONTEND_ACCESS_TOKEN,
            MEDIA_ID_1,
            google_cookies="OSID=dummy",
            token_id=7,
            project_id=PROJECT_ID,
        )

    async def test_flow_client_base_and_two_arg_get_media_compatibility(self):
        base_client = _FlowClientBase(proxy_manager=None)
        base_client._make_request = AsyncMock(
            return_value={"image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}}}
        )
        payload = [[[MEDIA_ID_1, None, [LH3_ASB_URL_1]]]]

        base_result = await base_client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=9,
            project_id=PROJECT_ID,
        )

        self.assertEqual(base_result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(
            base_result["media"],
            [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ],
        )
        base_client._make_request.assert_awaited_once()
        self.assertEqual(
            base_client._make_request.await_args.kwargs["url"],
            f"{base_client.api_base_url}/media/{MEDIA_ID_1}",
        )

        two_arg_client = _TwoArgGetMediaClient(SIGNED_URL_2)
        two_arg_result = await two_arg_client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=9,
            project_id=PROJECT_ID,
        )

        self.assertEqual(two_arg_result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual(two_arg_client.calls, [("", MEDIA_ID_1)])
        self.assertEqual(
            two_arg_result["media"][0]["image"]["generatedImage"]["fifeUrl"],
            SIGNED_URL_2,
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

    async def test_grpc_code_16_auth_detection_and_propagation(self):
        for auth_msg in (
            "Flow frontend RPC rejected: rpc=as29s, code=[16]",
            "Flow frontend RPC rejected: rpc=as29s, code=[16, 'unauthenticated']",
            "Flow frontend RPC rejected: rpc=as29s, code=16",
            "Flow frontend RPC rejected: rpc=as29s, code=16, extra",
        ):
            self.assertTrue(
                FlowFrontendMixin._is_frontend_auth_error(RuntimeError(auth_msg)),
                msg=auth_msg,
            )

        for non_auth_msg in (
            "Flow frontend RPC rejected: rpc=as29s, code=160",
            "Flow frontend RPC rejected: rpc=as29s, code=[160]",
            "Flow frontend RPC rejected: rpc=as29s, code=[160, 'other']",
            "Flow frontend RPC rejected: rpc=as29s, code=16.5",
            "Flow frontend RPC rejected: rpc=as29s, code=[5]",
        ):
            self.assertFalse(
                FlowFrontendMixin._is_frontend_auth_error(RuntimeError(non_auth_msg)),
                msg=non_auth_msg,
            )

        payload = [
            [
                [MEDIA_ID_1, None, [LH3_ASB_URL_1]],
                [MEDIA_ID_2, None, [SIGNED_URL_2]],
                [MEDIA_ID_3, None, [LH3_ASB_URL_2]],
            ]
        ]

        # code=[16] and scalar code=16 propagate immediately even when an inline URL exists
        for auth_msg in (
            "Flow frontend RPC rejected: rpc=as29s, code=[16]",
            "Flow frontend RPC rejected: rpc=as29s, code=16",
        ):
            self.client.get_media = AsyncMock(
                side_effect=[
                    RuntimeError(auth_msg),
                    {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_3}}},
                ]
            )
            with self.assertRaisesRegex(RuntimeError, r"code=\[?16"):
                await self.client._resolve_frontend_image_generation_response(
                    payload,
                    google_cookies="OSID=dummy",
                    token_id=5,
                    project_id=PROJECT_ID,
                )
            self.client.get_media.assert_awaited_once()

        # Non-auth code=160 must not be treated as auth error; partial inline result succeeds
        self.client.get_media = AsyncMock(
            side_effect=[
                RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=160"),
                {"image": {"generatedImage": {"fifeUrl": SIGNED_URL_3}}},
            ]
        )
        result = await self.client._resolve_frontend_image_generation_response(
            payload,
            google_cookies="OSID=dummy",
            token_id=5,
            project_id=PROJECT_ID,
        )
        self.assertEqual(result["frontendRpc"], "ogiZ0b+as29s")
        self.assertEqual([item["name"] for item in result["media"]], [MEDIA_ID_2, MEDIA_ID_3])

    async def test_flow_client_base_generate_image_propagates_auth_error_without_legacy_fallback(
        self,
    ):
        for auth_msg in (
            "Flow 登录认证失败：Google Cookie 已失效、不完整，或来自不同账号 (rpc=as29s, code=401)",
            "Flow frontend RPC rejected: rpc=as29s, code=[16]",
            "Flow frontend RPC rejected: rpc=as29s, code=16",
        ):
            with self.subTest(auth_msg=auth_msg):
                self.client._resolve_flow_frontend_cookie_storage = AsyncMock(
                    return_value="OSID=dummy"
                )
                self.client._acquire_image_launch_gate = AsyncMock(
                    return_value=(True, 0, 0)
                )
                self.client._release_image_launch_gate = AsyncMock()
                self.client._get_recaptcha_token = AsyncMock(
                    return_value=("CAPTCHA", None)
                )
                self.client._notify_browser_captcha_request_finished = AsyncMock()
                self.client._call_flow_frontend_rpc = AsyncMock(
                    return_value=[[[MEDIA_ID_1, None, [LH3_ASB_URL_1]]]]
                )
                self.client.get_media = AsyncMock(side_effect=RuntimeError(auth_msg))
                self.client._make_image_generation_request = AsyncMock()

                with patch.object(
                    type(config),
                    "flow_max_retries",
                    new_callable=PropertyMock,
                    return_value=2,
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        await _FlowClientBase.generate_image(
                            self.client,
                            at="access",
                            project_id=PROJECT_ID,
                            prompt="a ceramic cup",
                            model_name="BELUGA",
                            aspect_ratio="IMAGE_ASPECT_RATIO_SQUARE",
                            token_id=77,
                            google_cookies="OSID=dummy",
                        )

                self.assertEqual(str(ctx.exception), auth_msg)
                self.client._call_flow_frontend_rpc.assert_awaited_once()
                self.client.get_media.assert_awaited_once()
                self.client._make_image_generation_request.assert_not_awaited()
                self.client._notify_browser_captcha_request_finished.assert_awaited_once_with(
                    None
                )

    async def test_flow_client_base_generate_image_non_auth_error_still_falls_back_to_legacy(
        self,
    ):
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
            side_effect=RuntimeError("Flow frontend RPC rejected: rpc=as29s, code=[5]")
        )
        legacy_response = {
            "media": [
                {
                    "name": MEDIA_ID_1,
                    "image": {"generatedImage": {"fifeUrl": SIGNED_URL_1}},
                }
            ]
        }
        self.client._make_image_generation_request = AsyncMock(
            return_value=legacy_response
        )

        with patch.object(
            type(config),
            "flow_max_retries",
            new_callable=PropertyMock,
            return_value=2,
        ):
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

        self.assertEqual(result, legacy_response)
        self.assertEqual(trace["final_success_attempt"], 2)
        self.client._call_flow_frontend_rpc.assert_awaited_once()
        self.client._make_image_generation_request.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
