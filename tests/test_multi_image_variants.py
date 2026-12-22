"""Tests for 1..4 multi-image variants across Flow RPC, API routes, handler, and cache."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routes
from src.core.auth import verify_api_key_flexible
from src.api.routes import (
    _build_gemini_model_resource,
    _build_gemini_parts_from_output,
    _ensure_model_catalog_cache,
)
from src.core.model_resolver import extract_generation_extras
from src.core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
    GenerationConfigParam,
)
from src.services.file_cache import FileCache
from src.services.flow_client import FlowClient
from src.services.generation_handler import GenerationHandler


class MultiImageVariantsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FlowClient(None)

    def test_frontend_rpc_argument_single_and_multi_variants(self):
        arg1 = self.client._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="orange cat",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="tok",
            session_id="SESS-1",
            image_count=1,
        )
        self.assertEqual(len(arg1[1]), 1)
        self.assertEqual(arg1[2], 1)

        arg4 = self.client._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="orange cat",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="tok",
            session_id="SESS-4",
            image_count=4,
        )
        self.assertEqual(len(arg4[1]), 4)
        self.assertEqual(arg4[2], 4)
        uuids = {req[13] for req in arg4[1]}
        self.assertEqual(len(uuids), 4)
        for req in arg4[1]:
            self.assertEqual(req[12], "SESS-4")
            self.assertEqual(req[5], "BELUGA")

    def test_frontend_rpc_argument_clamps_out_of_range_counts(self):
        arg_low = self.client._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="cat",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="tok",
            session_id="SESS-L",
            image_count=0,
        )
        self.assertEqual(arg_low[2], 1)
        self.assertEqual(len(arg_low[1]), 1)

        arg_high = self.client._build_frontend_image_generation_argument(
            project_id="proj-1",
            prompt="cat",
            model_name="BELUGA",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            recaptcha_token="tok",
            session_id="SESS-H",
            image_count=10,
        )
        self.assertEqual(arg_high[2], 4)
        self.assertEqual(len(arg_high[1]), 4)

    def test_extract_generation_extras_openai_and_gemini_counts(self):
        openai_req = ChatCompletionRequest(
            model="gemini-3.1-flash-image",
            messages=[ChatMessage(role="user", content="draw a cat")],
            n=3,
        )
        self.assertEqual(extract_generation_extras(openai_req)["image_count"], 3)

        gemini_req = GeminiGenerateContentRequest(
            contents=[
                GeminiContent(role="user", parts=[GeminiPart(text="draw a cat")])
            ],
            generationConfig=GenerationConfigParam(candidateCount=4),
        )
        self.assertEqual(extract_generation_extras(gemini_req)["image_count"], 4)

        default_req = ChatCompletionRequest(
            model="gemini-3.1-flash-image",
            messages=[ChatMessage(role="user", content="draw a cat")],
        )
        self.assertIsNone(extract_generation_extras(default_req)["image_count"])

    def test_invalid_counts_are_rejected_before_generation(self):
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "local"
        openai = {"model": "gemini-3.1-flash-image", "messages": [{"role": "user", "content": "cat"}]}
        gemini = {"contents": [{"parts": [{"text": "cat"}]}]}
        with patch.object(routes, "_ensure_generation_handler") as get_handler, TestClient(app) as client:
            for count in (0, -1, 5, 1.5, True):
                for path, body in (
                    ("/v1/chat/completions", {**openai, "n": count}),
                    ("/v1/chat/completions", {**openai, "image_count": count, "stream": True}),
                    ("/v1beta/models/gemini-3.1-flash-image:generateContent",
                     {**gemini, "generationConfig": {"candidateCount": count}}),
                    ("/v1beta/models/gemini-3.1-flash-image:streamGenerateContent",
                     {**gemini, "generationConfig": {"imageConfig": {"numberOfImages": count}}}),
                ):
                    with self.subTest(count=count, path=path):
                        response = client.post(path, json=body)
                        self.assertIn(response.status_code, (400, 422))
            get_handler.assert_not_called()

    async def test_uncached_inline_images_never_enter_request_log(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        handler.db = SimpleNamespace(update_request_log=AsyncMock())
        inline = "data:image/jpeg;base64," + "A" * 65536
        remote = "https://example.org/image.png"
        urls = [inline, remote]
        response = {
            "url": inline,
            "generated_assets": {
                "type": "image", "final_image_url": inline, "final_image_urls": urls,
                "upscaled_image": {"resolution": "4K", "urls": urls},
            },
        }
        await handler._log_request(1, "generate_image", {}, response, 200, 1.0, log_id=2)
        saved = handler.db.update_request_log.await_args.kwargs["response_body"]
        self.assertNotIn("data:image/", saved)
        self.assertLess(len(saved), 512)
        assets = json.loads(saved)["generated_assets"]
        self.assertEqual(assets["final_image_urls"], [None, remote])
        self.assertEqual(assets["upscaled_image"]["urls"], [None, remote])
        self.assertEqual(response["url"], inline)
        self.assertEqual(urls[0], inline)

    def test_completion_response_single_and_multiple_images(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        single = json.loads(
            handler._create_completion_response(
                "http://127.0.0.1:8000/tmp/a.jpg", "image"
            )
        )
        self.assertEqual(
            single["choices"][0]["message"]["content"],
            "![Generated Image](http://127.0.0.1:8000/tmp/a.jpg)",
        )
        self.assertNotIn("urls", single)

        multi_urls = [
            "http://127.0.0.1:8000/tmp/1.jpg",
            "http://127.0.0.1:8000/tmp/2.jpg",
            "http://127.0.0.1:8000/tmp/3.jpg",
        ]
        multi = json.loads(handler._create_completion_response(multi_urls, "image"))
        self.assertEqual(multi["urls"], multi_urls)
        content = multi["choices"][0]["message"]["content"]
        for u in multi_urls:
            self.assertIn(f"![Generated Image]({u})", content)

    async def test_gemini_parts_extract_all_markdown_images(self):
        sample_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        uri = f"data:image/png;base64,{sample_b64}"
        output = f"![Generated Image]({uri})\n\n![Generated Image]({uri})"
        parts = await _build_gemini_parts_from_output(output)
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0]["inlineData"]["mimeType"], "image/png")
        self.assertEqual(parts[1]["inlineData"]["data"], sample_b64)

    async def test_candidate_and_image_counts_stream_and_json(self):
        urls = ["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="]
        handler = GenerationHandler.__new__(GenerationHandler)

        async def generate(*, stream, image_count, **kwargs):
            self.assertEqual(image_count, 2)
            self.assertEqual(kwargs["project_id_override"], "campaign")
            if stream:
                yield handler._create_stream_chunk("处理中")
                yield handler._create_stream_chunk(
                    "\n\n".join(f"![Generated Image]({url})" for url in urls),
                    finish_reason="stop",
                )
            else:
                yield handler._create_completion_response(urls)

        handler.handle_generation = generate
        model = "gemini-3.1-flash-image"
        raw = SimpleNamespace(headers={"host": "localhost", "x-forwarded-proto": "http"})
        with patch.object(routes, "generation_handler", handler):
            for separate in (True, False):
                config = {"imageConfig": {"numberOfImages": 2}}
                body = ChatCompletionRequest(
                    model=model,
                    project_id="campaign",
                    messages=[ChatMessage(role="user", content="cat")],
                    **({"n": 2} if separate else {"generationConfig": config}),
                )
                response = await routes.create_chat_completion(body, raw)
                result = json.loads(response.body)
                self.assertEqual(result["urls"], urls)
                body.stream = True
                stream = await routes.create_chat_completion(body, raw)
                events = [chunk[6:].strip() async for chunk in stream.body_iterator]
                self.assertEqual(events[-1], "[DONE]")
                self.assertEqual(len(json.loads(events[0])["choices"]), 1)
                expected = [f"![Generated Image]({url})" for url in urls]
                if not separate:
                    expected = ["\n\n".join(expected)]
                for data, field in [
                    (result, "message"),
                    (json.loads(events[-2]), "delta"),
                ]:
                    choices = data["choices"]
                    self.assertEqual(
                        [c["index"] for c in choices], list(range(len(expected)))
                    )
                    self.assertEqual([c[field]["content"] for c in choices], expected)
                    self.assertTrue(all(c["finish_reason"] == "stop" for c in choices))

                request = GeminiGenerateContentRequest(
                    contents=[
                        GeminiContent(role="user", parts=[GeminiPart(text="cat")])
                    ],
                    generationConfig={"projectId": "campaign", **({"candidateCount": 2} if separate else config)},
                )
                response = await routes.generate_content(model, request, raw)
                candidates = json.loads(response.body)["candidates"]
                stream = await routes.stream_generate_content(model, request, raw)
                events = [json.loads(chunk[6:]) async for chunk in stream.body_iterator]
                self.assertEqual(events[-1]["candidates"], candidates)
                self.assertEqual(
                    [c["index"] for c in candidates], list(range(len(expected)))
                )
                self.assertTrue(all(c["finishReason"] == "STOP" for c in candidates))
                parts = [
                    [part["inlineData"]["data"] for part in c["content"]["parts"]]
                    for c in candidates
                ]
                self.assertEqual(
                    parts, [["YQ=="], ["Yg=="]] if separate else [["YQ==", "Yg=="]]
                )

    async def test_upscale_records_fallback_before_caching(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        token = SimpleNamespace(
            id=1, at="local", image_concurrency=1, user_paygate_tier="FREE"
        )
        media = [
            {
                "name": str(i),
                "image": {"generatedImage": {"fifeUrl": f"https://example.org/{i}"}},
            }
            for i in range(2)
        ]
        handler.file_cache = SimpleNamespace(
            download_and_cache=AsyncMock(return_value="origin.jpg")
        )
        handler.flow_client = SimpleNamespace(
            generate_image=AsyncMock(return_value=({"media": media}, "session", {}))
        )
        model = {
            "model_name": "BELUGA",
            "aspect_ratio": "16:9",
            "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
        }
        large = "https://example.org/large"
        for results, fallback in [
            ([large, large], []),
            ([large, RuntimeError("unavailable")], [1]),
            ([None, None], [0, 1]),
        ]:
            state = {"base_url": "http://localhost"}
            handler.flow_client.upsample_image = AsyncMock(side_effect=results)
            with patch(
                "src.services.generation_handler.config",
                cache_enabled=True,
                cache_base_url="",
            ):
                chunks = [
                    chunk
                    async for chunk in handler._handle_image_generation(
                        token,
                        "project",
                        model,
                        "cat",
                        None,
                        False,
                        response_state=state,
                        image_count=2,
                    )
                ]
            marker = state["generated_assets"]["upscaled_image"]
            self.assertEqual(json.loads(chunks[-1])["urls"], state["urls"])
            if fallback:
                self.assertNotIn("resolution", marker)
                self.assertTrue(marker["failed"])
                self.assertEqual(marker["requested_resolution"], "4K")
                self.assertEqual(marker["fallback_indices"], fallback)
                self.assertEqual(
                    marker["delivery_mode"],
                    "partial_fallback" if len(fallback) == 1 else "origin_fallback",
                )
                self.assertEqual(state["urls"][-1], "http://localhost/tmp/origin.jpg")
            else:
                self.assertEqual(marker["resolution"], "4K")
                self.assertEqual(marker["urls"], [large, large])

    async def test_file_cache_handles_data_uri_directly(self):
        sample_bytes = b"\x89PNG\r\n\x1a\nhello-cache"
        data_uri = "data:image/png;base64," + base64.b64encode(sample_bytes).decode(
            "ascii"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = FileCache(cache_dir=tmpdir, default_timeout=3600)
            filename = await cache.download_and_cache(data_uri, "image")
            cached_path = Path(tmpdir) / filename
            self.assertTrue(cached_path.exists())
            self.assertEqual(cached_path.read_bytes(), sample_bytes)

    def test_model_catalog_advertises_multi_image_capabilities(self):
        catalog = _ensure_model_catalog_cache()
        openai_data = json.loads(catalog["openai_bytes"].decode("utf-8"))["data"]
        img_model = next(
            (m for m in openai_data if m["id"] == "gemini-3.1-flash-image"), None
        )
        self.assertIsNotNone(img_model)
        self.assertEqual(img_model.get("capabilities", {}).get("max_image_variants"), 4)

        gemini_res = _build_gemini_model_resource("gemini-3.1-flash-image", "desc")
        self.assertEqual(gemini_res.get("maxCandidateCount"), 4)


if __name__ == "__main__":
    unittest.main()
