"""Tests for 1..4 multi-image variants across Flow RPC, API routes, handler, and cache."""

import base64
import json
import tempfile
import unittest
from pathlib import Path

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
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="draw a cat")])],
            generationConfig=GenerationConfigParam(candidateCount=4),
        )
        self.assertEqual(extract_generation_extras(gemini_req)["image_count"], 4)

        clamped_req = ChatCompletionRequest(
            model="gemini-3.1-flash-image",
            messages=[ChatMessage(role="user", content="draw a cat")],
            n=9,
        )
        self.assertEqual(extract_generation_extras(clamped_req)["image_count"], 4)

        default_req = ChatCompletionRequest(
            model="gemini-3.1-flash-image",
            messages=[ChatMessage(role="user", content="draw a cat")],
        )
        self.assertIsNone(extract_generation_extras(default_req)["image_count"])

    def test_completion_response_single_and_multiple_images(self):
        handler = GenerationHandler.__new__(GenerationHandler)
        single = json.loads(
            handler._create_completion_response("http://127.0.0.1:8000/tmp/a.jpg", "image")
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

    async def test_file_cache_handles_data_uri_directly(self):
        sample_bytes = b"\x89PNG\r\n\x1a\nhello-cache"
        data_uri = "data:image/png;base64," + base64.b64encode(sample_bytes).decode("ascii")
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
