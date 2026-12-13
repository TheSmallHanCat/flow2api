"""Omni video edit (source video + optional image references).

Request shapes follow flow.google.com's own web client (Dec 2026): uploading a
5.01 s clip and generating with it as an "ingredient" sends rpc jIps6 with
videoModelKey macaron_cookie_edit. These tests exercise the real builders and
parsers directly; nothing is mocked.
"""

import base64
import json
import unittest

from fastapi import HTTPException

from src.api.routes import (
    _extract_prompt_and_images_from_gemini_contents,
    _extract_source_videos_from_gemini_contents,
    _validate_source_videos,
)
from src.core.models import GeminiContent
from src.services.flow_client import FlowClient
from src.services.generation_handler import MODEL_CONFIG


PROJECT_ID = "01234567-89ab-cdef-0123-456789abcdef"
VIDEO_ID = "11111111-1111-4111-8111-111111111111"
IMAGE_ID = "22222222-2222-4222-8222-222222222222"
WORKFLOW_ID = "33333333-3333-4333-8333-333333333333"
PROMPT = "Same motion as the reference video, but replace the square."


def _edit_argument(client: FlowClient, references=None, duration=5.01):
    return client._build_frontend_video_generation_argument(
        project_id=PROJECT_ID,
        prompt=PROMPT,
        model_key="macaron_cookie_edit",
        aspect_ratio="VIDEO_ASPECT_RATIO_PORTRAIT",
        recaptcha_token="recaptcha-token",
        session_id="SESSION-ID",
        mode="edit",
        video_media_id=VIDEO_ID,
        reference_media_ids=references,
        source_duration_seconds=duration,
    )


class OmniVideoEditArgumentTests(unittest.TestCase):
    def setUp(self):
        self.client = FlowClient(proxy_manager=None)

    def test_video_only_edit_matches_web_client_jips6_request(self):
        rpc_id, argument = _edit_argument(self.client)

        self.assertEqual(rpc_id, "jIps6")
        request = argument[0][0]
        self.assertEqual(
            request[0], [None, VIDEO_ID, 0, 150, None, [], [5, 10000000]]
        )
        self.assertEqual(request[1], [None, None, [[[PROMPT]]]])
        self.assertEqual(request[2], "macaron_cookie_edit")
        self.assertEqual(request[3], 1)  # portrait
        self.assertEqual(request[4][:5], [None, None, None, None, "SESSION-ID"])
        self.assertEqual(len(request), 5)  # no reference slot without images
        self.assertEqual(argument[1][1], 22)
        self.assertEqual(argument[1][5], PROJECT_ID)
        self.assertEqual(argument[1][10], ["recaptcha-token", 1])
        self.assertEqual(argument[2][1], 2)

    def test_edit_with_image_reference_appends_reference_slot(self):
        _, argument = _edit_argument(self.client, references=[IMAGE_ID, " "])

        request = argument[0][0]
        self.assertEqual(request[5:], [None, None, None, [[None, IMAGE_ID]]])

    def test_edit_without_duration_is_rejected(self):
        with self.assertRaises(ValueError):
            _edit_argument(self.client, duration=0)

    def test_source_segment_uses_thirtieths_of_a_second(self):
        segment = self.client._frontend_video_source_segment(VIDEO_ID, 8.0)
        self.assertEqual(segment[2:4], [0, 240])
        self.assertEqual(segment[6], [8, 0])

        segment = self.client._frontend_video_source_segment(VIDEO_ID, 12.5)
        self.assertEqual(segment[2:4], [0, 375])
        self.assertEqual(segment[6], [12, 500000000])


class FlowVideoUploadParsingTests(unittest.TestCase):
    def test_upload_headers_follow_resumable_protocol(self):
        start = FlowClient._flow_video_upload_headers(
            "start",
            {"X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Header-Content-Length": "1000000"},
        )
        self.assertEqual(start["X-Goog-Upload-Command"], "start")
        self.assertEqual(start["X-Goog-Upload-Protocol"], "resumable")
        self.assertEqual(start["Origin"], "https://flow.google.com")

        finalize = FlowClient._flow_video_upload_headers(
            "upload, finalize", {"X-Goog-Upload-Offset": "0"}
        )
        self.assertEqual(finalize["X-Goog-Upload-Command"], "upload, finalize")
        self.assertEqual(finalize["X-Goog-Upload-Offset"], "0")
        self.assertNotIn("X-Goog-Upload-Protocol", finalize)

    def test_finalize_response_yields_media_id_and_length(self):
        text = json.dumps(
            {
                "mediaId": VIDEO_ID,
                "media": {
                    "name": VIDEO_ID,
                    "projectId": PROJECT_ID,
                    "mediaMetadata": {
                        "mediaStatus": {"mediaGenerationStatus": "MEDIA_GENERATION_STATUS_PENDING"}
                    },
                    "video": {
                        "dimensions": {"width": 720, "height": 1280, "length": "5s"},
                        "userUploadedVideo": {"encodedVideo": ""},
                    },
                },
            }
        )
        uploaded = FlowClient._parse_flow_video_upload_response(text)
        self.assertEqual(uploaded["mediaId"], VIDEO_ID)
        self.assertEqual((uploaded["width"], uploaded["height"]), (720, 1280))
        self.assertEqual(uploaded["durationSeconds"], 5.0)

    def test_finalize_response_without_media_id_fails(self):
        with self.assertRaises(RuntimeError):
            FlowClient._parse_flow_video_upload_response(json.dumps({"media": {}}))
        with self.assertRaises(RuntimeError):
            FlowClient._parse_flow_video_upload_response("<html>")

    def test_media_status_reads_processing_then_ready(self):
        processing = [
            VIDEO_ID, PROJECT_ID, WORKFLOW_ID, None, None,
            [[1700000000, 0], None, None, None, None, None, [None, None, None, None, 1], None, [1], 1],
            None,
            [None, [720, 1280, [5]], None, None, [""]],
        ]
        ready = [
            VIDEO_ID, PROJECT_ID, WORKFLOW_ID, None, None,
            [[1700000000, 0], None, None, None, None, None, [None, None, None, None, 1], None, [3], 1,
             "https://flow-content.google/image/x", None, None, 1000000],
            None,
            [None, [1280, 2274, [5, 10000000]], None, None, ["", None, "https://flow-content.google/video/x"]],
        ]
        self.assertEqual(FlowClient._parse_flow_media_status(processing), (1, 5.0))
        self.assertEqual(FlowClient._parse_flow_media_status(ready), (3, 5.01))
        self.assertEqual(FlowClient._parse_flow_media_status([ready]), (3, 5.01))
        self.assertEqual(FlowClient._parse_flow_media_status(None), (None, None))

    def test_duration_parser_accepts_flow_formats(self):
        parse = FlowClient._parse_flow_duration_seconds
        self.assertEqual(parse("5s"), 5.0)
        self.assertEqual(parse("12.5s"), 12.5)
        self.assertEqual(parse([5, 10000000]), 5.01)
        self.assertEqual(parse([8]), 8.0)
        self.assertIsNone(parse("five"))
        self.assertIsNone(parse(None))


def _gemini_content(*parts):
    return GeminiContent.model_validate({"role": "user", "parts": list(parts)})


VIDEO_PART = {"inlineData": {"mimeType": "video/mp4", "data": base64.b64encode(b"mp4-bytes").decode()}}
IMAGE_PART = {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"png-bytes").decode()}}


class GeminiSourceVideoRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_parts_become_source_videos_not_images(self):
        contents = [_gemini_content({"text": PROMPT}, VIDEO_PART, IMAGE_PART)]

        prompt, images = await _extract_prompt_and_images_from_gemini_contents(contents)
        videos = _extract_source_videos_from_gemini_contents(contents)

        self.assertEqual(prompt, PROMPT)
        self.assertEqual(images, [b"png-bytes"])
        self.assertEqual(videos, [b"mp4-bytes"])

    def test_source_video_requires_an_omni_model(self):
        omni_model = next(name for name, cfg in MODEL_CONFIG.items() if cfg.get("video_type") == "omni")
        other_model = next(name for name, cfg in MODEL_CONFIG.items() if cfg.get("video_type") == "t2v")

        _validate_source_videos(omni_model, [b"clip"])
        _validate_source_videos(other_model, [])
        with self.assertRaises(HTTPException) as non_omni:
            _validate_source_videos(other_model, [b"clip"])
        self.assertEqual(non_omni.exception.status_code, 400)
        with self.assertRaises(HTTPException) as too_many:
            _validate_source_videos(omni_model, [b"a", b"b"])
        self.assertEqual(too_many.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
