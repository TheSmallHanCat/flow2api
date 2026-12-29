"""Omni video edit (source video + optional image references).

Request shapes follow flow.google.com's own web client (Dec 2026): uploading a
5.01 s clip and generating with it as an "ingredient" sends rpc jIps6 with
videoModelKey macaron_cookie_edit. These tests exercise the real builders and
parsers directly with simulated network calls.
"""

import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api import routes
from src.core.auth import verify_api_key_flexible
from src.core.i18n import I18nMiddleware

from src.api.routes import (
    _extract_prompt_and_images_from_gemini_contents,
    _extract_source_videos_from_gemini_contents,
    _validate_source_videos,
)
from src.core.models import GeminiContent
from src.services.flow_client import FlowClient
from src.services.generation_handler import MODEL_CONFIG, GenerationHandler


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


class OfflineUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_finalize_and_wait_for_processed_duration(self):
        client = FlowClient(proxy_manager=None)
        upload_url = "https://flow.google.com/upload/offline"

        async def request(**kwargs):
            if kwargs["headers"]["X-Goog-Upload-Command"] == "start":
                self.assertTrue(kwargs["url"].endswith("/" + PROJECT_ID))
                kwargs["response_headers_out"]["x-goog-upload-url"] = upload_url
                return ""
            self.assertEqual(kwargs["url"], upload_url)
            self.assertEqual(kwargs["raw_body"], b"clip")
            return json.dumps({"mediaId": VIDEO_ID})

        client._make_text_request = AsyncMock(side_effect=request)
        client._current_rpc = AsyncMock(return_value=[
            VIDEO_ID, PROJECT_ID, WORKFLOW_ID, None, None, [None] * 8 + [[3]],
            None, [None, [720, 1280, [5, 10000000]]],
        ])
        result = await client.upload_video("local", b"clip", project_id=PROJECT_ID, google_cookies="[]")
        self.assertEqual(result["durationSeconds"], 5.01)
        self.assertEqual(client._make_text_request.await_count, 2)
        self.assertEqual(client._current_rpc.await_args.kwargs["project_id"], PROJECT_ID)


class GeminiSourceVideoRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_dispatches_uploaded_video_and_images_to_the_selected_project(self):
        request = routes.GeminiGenerateContentRequest(
            contents=[_gemini_content({"text": PROMPT}, VIDEO_PART, IMAGE_PART)],
            generationConfig={"projectId": PROJECT_ID},
        )
        normalized = await routes._normalize_gemini_request("omni-1.2-flash", request)
        client = SimpleNamespace(
            upload_video=AsyncMock(return_value={"mediaId": VIDEO_ID, "durationSeconds": 5.01}),
            upload_image=AsyncMock(return_value=IMAGE_ID),
            generate_video_edit=AsyncMock(return_value={
                "direct_media": True, "video_url": "https://example.invalid/result.mp4",
            }),
        )
        handler = GenerationHandler(
            flow_client=client,
            token_manager=SimpleNamespace(record_usage=AsyncMock(), record_success=AsyncMock()),
            load_balancer=Mock(get_token_quota_exhausted_keys=Mock(return_value=[])),
            db=None, concurrency_manager=None, proxy_manager=None,
        )
        handler._update_request_log_progress = AsyncMock()
        handler._log_request = AsyncMock()
        result = handler._create_generation_result()
        chunks = [chunk async for chunk in handler._handle_video_generation(
            token=SimpleNamespace(id=1, at="local", user_paygate_tier="PAYGATE_TIER_TWO", video_concurrency=1),
            project_id=normalized.project_id,
            model_config=MODEL_CONFIG[normalized.model],
            prompt=normalized.prompt,
            images=normalized.images,
            source_videos=normalized.source_videos,
            stream=False,
            generation_result=result,
            request_log_state={},
        )]
        self.assertTrue(result["success"], chunks)
        self.assertEqual(client.upload_video.await_args.args[1], b"mp4-bytes")
        self.assertEqual(client.upload_image.await_args.args[1], b"png-bytes")
        for upload in (client.upload_image, client.upload_video):
            self.assertEqual(upload.await_args.kwargs["project_id"], PROJECT_ID)
        client.generate_video_edit.assert_awaited_once()
        edit = client.generate_video_edit.await_args.kwargs
        self.assertEqual(edit["project_id"], PROJECT_ID)
        self.assertEqual(edit["video_media_id"], VIDEO_ID)
        self.assertEqual(edit["video_duration_seconds"], 5.01)
        self.assertEqual(edit["reference_media_ids"], [IMAGE_ID])

    def test_chat_contents_passes_source_video_in_both_response_modes(self):
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "local"
        calls = []

        async def generate(**kwargs):
            calls.append(kwargs)
            yield json.dumps({"choices": []})

        handler = SimpleNamespace(handle_generation=generate)
        with patch.object(routes, "generation_handler", handler), TestClient(app) as client:
            for stream in (False, True):
                response = client.post("/v1/chat/completions", json={
                    "model": "omni-1.2-flash",
                    "contents": [{"parts": [{"text": PROMPT}, VIDEO_PART, IMAGE_PART]}],
                    "project_id": PROJECT_ID,
                    "stream": stream,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(calls[-1].get("source_videos"), [b"mp4-bytes"])
                self.assertEqual(calls[-1]["images"], [b"png-bytes"])
                self.assertEqual(calls[-1]["project_id_override"], PROJECT_ID)
        self.assertEqual(len(calls), 2)

    def test_invalid_edit_input_is_rejected_before_generation(self):
        app = FastAPI()
        app.include_router(routes.router)
        app.add_middleware(I18nMiddleware)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "local"
        model = "omni-1.2-flash"
        cases = [
            (model, {"inlineData": {"mimeType": "video/mp4", "data": value}})
            for value in ("", "!", "a", "YQ==!")
        ]
        cases.append(("omni-1.2-flash-8s-landscape-360p", VIDEO_PART))
        handler = Mock()
        with patch.object(routes, "generation_handler", handler), TestClient(app) as client:
            for name, part in cases:
                for method in ("generateContent", "streamGenerateContent"):
                    with self.subTest(model=name, part=part, method=method):
                        response = client.post(
                            f"/v1beta/models/{name}:{method}",
                            json={"contents": [{"parts": [{"text": PROMPT}, part]}]},
                        )
                        self.assertEqual(response.status_code, 400)
            for language, expected in (("zh-CN", "源视频的 Base64 编码无效。"), ("en", "Invalid Base64 video data")):
                response = client.post(
                    f"/v1beta/models/{model}:generateContent",
                    json={"contents": [{"parts": [{"text": PROMPT}, cases[1][1]]}]},
                    headers={"Accept-Language": language},
                )
                self.assertEqual(response.json()["error"]["message"], expected)
            handler.handle_generation.assert_not_called()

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
