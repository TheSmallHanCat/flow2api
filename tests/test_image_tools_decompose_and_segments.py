import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from fastapi import HTTPException
from PIL import Image

from src.services.flow_frontend import FlowFrontendMixin
from src.services.image_tools import (
    compute_alpha_box,
    compute_pixel_box,
    download_and_package_layers,
    enrich_segments_result,
    is_retryable_flow_tool_error,
)


def _make_png(width: int, height: int, rgba=(255, 0, 0, 255), box=None) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0) if box else rgba)
    if box:
        x1, y1, x2, y2 = box
        for x in range(x1, x2):
            for y in range(y1, y2):
                img.putpixel((x, y), rgba)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeLayersClient(FlowFrontendMixin):
    FRONTEND_ACCESS_TOKEN = "flow-frontend-cookie"

    def __init__(self):
        self.called_ids = []

    async def get_media(self, at, media_name, google_cookies=None, token_id=None, project_id=None):
        self.called_ids.append(media_name)
        if media_name.startswith("11111111-"):
            return {"image": {"generatedImage": {"fifeUrl": "https://cdn.example/bg.jpg"}}}
        if media_name.startswith("22222222-"):
            return {"image": {"generatedImage": {"fifeUrl": "https://cdn.example/fg.png"}}}
        raise RuntimeError("NOT_FOUND")


class ImageToolsDecomposeAndSegmentsTests(unittest.TestCase):
    def test_resolve_frontend_layers_prioritizes_name_over_media_id(self):
        client = _FakeLayersClient()
        payload = [[
            ["11111111-1111-4111-8111-111111111111", None, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"],
            ["22222222-2222-4222-8222-222222222222", None, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
        ]]
        res = asyncio.run(client._resolve_frontend_layers_response(payload, project_id="proj-1"))
        self.assertEqual(res["frontendRpc"], "b7qELb+as29s")
        self.assertEqual(len(res["layers"]), 2)
        self.assertTrue(res["layers"][0]["is_background"])
        self.assertFalse(res["layers"][1]["is_background"])
        self.assertEqual(res["layers"][0]["url"], "https://cdn.example/bg.jpg")
        self.assertEqual(res["layers"][1]["url"], "https://cdn.example/fg.png")
        self.assertEqual(
            client.called_ids,
            [
                "11111111-1111-4111-8111-111111111111",
                "22222222-2222-4222-8222-222222222222",
            ],
        )

    def test_download_and_package_layers_produces_alpha_box_composite_and_zip(self):
        bg_bytes = _make_png(64, 64, rgba=(10, 20, 30, 255))
        fg_bytes = _make_png(64, 64, rgba=(255, 0, 0, 255), box=(10, 12, 30, 40))

        async def _fake_dl(url: str):
            return bg_bytes if "bg" in url else fg_bytes

        with tempfile.TemporaryDirectory() as tmp:
            res = asyncio.run(
                download_and_package_layers(
                    {
                        "layers": [
                            {"index": 0, "is_background": True, "name": "bg", "url": "https://cdn/bg.png"},
                            {"index": 1, "is_background": False, "name": "fg", "url": "https://cdn/fg.png"},
                        ]
                    },
                    media_id="media-1",
                    downloader=_fake_dl,
                    cache_dir=Path(tmp),
                    base_url="http://localhost:8000",
                )
            )
            self.assertTrue(res["zip_url"].startswith("http://localhost:8000/tmp/"))
            self.assertTrue(res["composite_preview_url"].startswith("http://localhost:8000/tmp/"))
            self.assertEqual(
                res["layers"][1]["alpha_box"],
                {"x1": 10, "y1": 12, "x2": 30, "y2": 40, "width": 20, "height": 28},
            )
            zip_name = res["zip_url"].rsplit("/", 1)[-1]
            with zipfile.ZipFile(Path(tmp) / zip_name, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.json", names)
                self.assertIn("composite_preview.png", names)

    def test_enrich_segments_computes_pixel_box_and_crops(self):
        src = _make_png(100, 200, rgba=(0, 128, 255, 255))
        with tempfile.TemporaryDirectory() as tmp:
            res = asyncio.run(
                enrich_segments_result(
                    {"segments": [{"label": "cat", "box": [100, 200, 600, 800]}]},
                    image_bytes=src,
                    include_crops=True,
                    cache_dir=Path(tmp),
                    base_url="http://localhost:8000",
                )
            )
            self.assertEqual(res["image_size"], {"width": 100, "height": 200})
            seg = res["segments"][0]
            self.assertEqual(
                seg["pixel_box"],
                {"x1": 20, "y1": 20, "x2": 80, "y2": 120, "width": 60, "height": 100},
            )
            self.assertTrue(seg["crop_url"].startswith("http://localhost:8000/tmp/"))
            crop_file = Path(tmp) / seg["crop_url"].rsplit("/", 1)[-1]
            self.assertTrue(crop_file.exists())
            with Image.open(crop_file) as cropped:
                self.assertEqual(cropped.size, (60, 100))

    def test_retryable_flow_tool_error_policy(self):
        self.assertFalse(is_retryable_flow_tool_error(RuntimeError("FLOW_SDK_REQUIRED")))
        self.assertFalse(is_retryable_flow_tool_error(RuntimeError("MODEL_REQUIREMENT_MISMATCH")))
        self.assertFalse(is_retryable_flow_tool_error(RuntimeError("code=[3] INVALID_ARGUMENT")))
        self.assertTrue(
            is_retryable_flow_tool_error(
                RuntimeError("code=[7] PERMISSION_DENIED"), has_fixed_media_id=True
            )
        )
        self.assertTrue(is_retryable_flow_tool_error(HTTPException(status_code=503, detail="busy")))


if __name__ == "__main__":
    unittest.main()
