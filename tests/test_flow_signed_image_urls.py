"""Signed lh3 image links returned by the Flow frontend image RPC (ogiZ0b)."""

import base64
import unittest
from unittest.mock import AsyncMock, patch

from src.services.flow_client import FlowClient


MEDIA_ID = "11111111-2222-4333-8444-555555555555"
SIGNED_URL = "https://lh3.googleusercontent.com/asb/AEOJRH-signed-example"
REDIRECT_URL = "https://lh3.google.com/rd-asb/AEOJRH-redirect-example=s512"
COOKIES = "SID=sid-value; __Secure-1PSID=psid-value"


def _signed_payload():
    # Shape observed on 2026-12-15: the media entry no longer contains "/image/" URLs.
    return [
        [
            [
                MEDIA_ID,
                None,
                "66666666-7777-4888-9999-aaaaaaaaaaaa",
                None,
                None,
                [None, None, None, None, None, SIGNED_URL],
                [[None, 1, None, None, None, None, 1, "prompt", 36, None, None, None, None, SIGNED_URL]],
            ]
        ]
    ]


class _Response:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class _Session:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, **kwargs):
        self.requests.append((url, headers or {}))
        return self.responses[url]


class SignedImageUrlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FlowClient(None)

    def test_signed_lh3_link_is_accepted_as_image_media(self):
        result = self.client._normalize_frontend_image_generation_response(
            _signed_payload()
        )
        self.assertEqual(result["media"][0]["name"], MEDIA_ID)
        self.assertEqual(
            result["media"][0]["image"]["generatedImage"]["fifeUrl"], SIGNED_URL
        )

    def test_signed_lh3_link_is_not_treated_as_video(self):
        self.assertEqual(
            self.client._find_flow_content_url(SIGNED_URL, "video"), ""
        )

    async def test_signed_link_is_downloaded_with_session_at_full_size(self):
        preview = b"p" * 10
        original = b"o" * 100
        session = _Session(
            {
                SIGNED_URL: _Response(302, headers={"location": REDIRECT_URL}),
                REDIRECT_URL: _Response(200, preview, {"content-type": "image/png"}),
                REDIRECT_URL[: -len("=s512")] + "=s0": _Response(
                    200, original, {"content-type": "image/png"}
                ),
            }
        )
        result = self.client._normalize_frontend_image_generation_response(
            _signed_payload()
        )
        with patch("src.services.flow_frontend.AsyncSession", return_value=session):
            result = await self.client._inline_signed_frontend_images(
                result, google_cookies=COOKIES
            )

        fife_url = result["media"][0]["image"]["generatedImage"]["fifeUrl"]
        self.assertEqual(
            fife_url, "data:image/png;base64," + base64.b64encode(original).decode()
        )
        self.assertTrue(all("Cookie" in headers for _, headers in session.requests))

    async def test_failed_download_keeps_original_link(self):
        session = _Session({SIGNED_URL: _Response(403, b"denied")})
        result = self.client._normalize_frontend_image_generation_response(
            _signed_payload()
        )
        with patch("src.services.flow_frontend.AsyncSession", return_value=session):
            result = await self.client._inline_signed_frontend_images(
                result, google_cookies=COOKIES
            )
        self.assertEqual(
            result["media"][0]["image"]["generatedImage"]["fifeUrl"], SIGNED_URL
        )

    async def test_legacy_image_links_are_not_refetched(self):
        legacy = {
            "media": [
                {
                    "name": MEDIA_ID,
                    "image": {
                        "generatedImage": {
                            "fifeUrl": "https://storage.googleapis.com/x/image/y.png"
                        }
                    },
                }
            ]
        }
        self.client._resolve_flow_frontend_cookie_storage = AsyncMock()
        result = await self.client._inline_signed_frontend_images(
            legacy, google_cookies=COOKIES
        )
        self.assertIs(result, legacy)
        self.client._resolve_flow_frontend_cookie_storage.assert_not_called()


if __name__ == "__main__":
    unittest.main()
