"""Image generation replies that no longer carry a signed download link.

Since mid-December 2026 rpc ogiZ0b points at lh3.googleusercontent.com/asb/,
which answers 403 outside the Flow page, where it used to return a signed
flow-content.google/image/ link. The reply shapes below were captured from
flow.google.com on 2026-12-16. These tests exercise the real parsers; nothing
is mocked, so the as29s lookup itself is covered by the live check in the
commit message rather than here.
"""

import unittest

from src.services.flow_client import FlowClient


MEDIA_ID = "7ad01c8f-239e-4847-a57e-13930187cc10"
WORKFLOW_ID = "c0ea7120-c11e-4843-9d04-ba982e11c315"
PROMPT = "A small green ceramic teapot on a plain white table, studio light"
UNSIGNED_URL = "https://lh3.googleusercontent.com/asb/AEOJRHcPu2EYZ-U8gm_iC9M8VafOzbWecg2vR08B2"
SIGNED_URL = (
    f"https://flow-content.google/image/{MEDIA_ID}"
    "?Expires=1797435648&KeyName=labs-flow-prod-cdn-key&Signature=signature"
)


def _generation_reply(image_url: str):
    return [
        [
            [
                MEDIA_ID,
                None,
                WORKFLOW_ID,
                None,
                None,
                [None, None, None, None, None, image_url],
                [[None, 1976186978, None, None, None, None, 1, PROMPT], None, [2048, 2048]],
            ]
        ],
        [[WORKFLOW_ID, None, None, ["Green ceramic teapot on table"]]],
    ]


class UnsignedImageReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FlowClient(None)

    def test_unsigned_link_is_not_a_downloadable_image(self):
        with self.assertRaisesRegex(RuntimeError, "no downloadable media"):
            self.client._normalize_frontend_image_generation_response(
                _generation_reply(UNSIGNED_URL)
            )

    def test_media_ids_are_read_from_a_reply_without_a_signed_link(self):
        self.assertEqual(
            self.client._frontend_image_media_ids(_generation_reply(UNSIGNED_URL)),
            [MEDIA_ID],
        )

    def test_media_ids_are_empty_for_a_reply_without_media(self):
        self.assertEqual(self.client._frontend_image_media_ids([[], []]), [])
        self.assertEqual(self.client._frontend_image_media_ids(None), [])

    async def test_signed_reply_is_returned_without_a_media_lookup(self):
        result = await self.client._resolve_frontend_image_generation_result(
            _generation_reply(SIGNED_URL)
        )
        self.assertEqual(
            result,
            {
                "media": [
                    {
                        "name": MEDIA_ID,
                        "image": {"generatedImage": {"fifeUrl": SIGNED_URL}},
                    }
                ],
                "frontendRpc": "ogiZ0b",
            },
        )

    async def test_reply_without_media_still_fails(self):
        with self.assertRaisesRegex(RuntimeError, "no downloadable media"):
            await self.client._resolve_frontend_image_generation_result([[], []])


if __name__ == "__main__":
    unittest.main()
