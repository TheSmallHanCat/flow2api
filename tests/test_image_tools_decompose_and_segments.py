import asyncio
import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from PIL import Image

from src.api import routes
from src.services.flow_frontend import FlowFrontendMixin
from src.services.image_tools import (
    download_and_package_layers,
    enrich_segments_result,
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

    async def get_media(
        self, at, media_name, google_cookies=None, token_id=None, project_id=None
    ):
        self.called_ids.append(media_name)
        if media_name.startswith("11111111-"):
            return {
                "image": {"generatedImage": {"fifeUrl": "https://cdn.example/bg.jpg"}}
            }
        if media_name.startswith("22222222-"):
            return {
                "image": {"generatedImage": {"fifeUrl": "https://cdn.example/fg.png"}}
            }
        raise RuntimeError("NOT_FOUND")


class ImageToolsDecomposeAndSegmentsTests(unittest.TestCase):
    def test_resolve_frontend_layers_prioritizes_name_over_media_id(self):
        client = _FakeLayersClient()
        payload = [
            [
                [
                    "11111111-1111-4111-8111-111111111111",
                    None,
                    "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                ],
                [
                    "22222222-2222-4222-8222-222222222222",
                    None,
                    "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                ],
            ]
        ]
        res = asyncio.run(
            client._resolve_frontend_layers_response(payload, project_id="proj-1")
        )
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
                            {
                                "index": 0,
                                "is_background": True,
                                "name": "bg",
                                "url": "https://cdn/bg.png",
                            },
                            {
                                "index": 1,
                                "is_background": False,
                                "name": "fg",
                                "url": "https://cdn/fg.png",
                            },
                        ]
                    },
                    media_id="media-1",
                    downloader=_fake_dl,
                    cache_dir=Path(tmp),
                    base_url="http://localhost:8000",
                )
            )
            self.assertTrue(res["zip_url"].startswith("http://localhost:8000/tmp/"))
            self.assertTrue(
                res["composite_preview_url"].startswith("http://localhost:8000/tmp/")
            )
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


class ImageToolRoutesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)
        token = SimpleNamespace(id=3, at="local", google_cookies=None)
        self.client = SimpleNamespace(
            decompose_image_layers=AsyncMock(
                return_value={
                    "layers": [
                        {"index": 0, "name": "bg", "url": "https://cdn.example/layer"}
                    ]
                }
            ),
            segment_image=AsyncMock(
                return_value={"segments": [{"box": [0, 0, 500, 500]}]}
            ),
            upload_image=AsyncMock(return_value="uploaded"),
        )
        self.handler = SimpleNamespace(
            flow_client=self.client,
            load_balancer=SimpleNamespace(
                select_token=AsyncMock(return_value=token),
                is_token_quota_exhausted=Mock(return_value=False),
            ),
            token_manager=SimpleNamespace(
                ensure_valid_token=AsyncMock(return_value=token),
                ensure_project_exists=AsyncMock(return_value="project"),
            ),
            file_cache=SimpleNamespace(cache_dir=self.cache),
            _get_base_url=lambda state: state["base_url"],
            _log_request=AsyncMock(),
        )
        self.enterContext(patch.object(routes, "generation_handler", self.handler))
        self.download = self.enterContext(
            patch.object(
                routes,
                "retrieve_image_data",
                new=AsyncMock(return_value=_make_png(40, 32)),
            )
        )
        self.http = SimpleNamespace(
            headers={"host": "localhost", "x-forwarded-proto": "https"}
        )
        self.request = routes.FlowMediaToolRequest(
            mediaId="source", download_local=True
        )

    def assert_one_submission(self, status):
        self.client.decompose_image_layers.assert_awaited_once()
        self.handler.load_balancer.select_token.assert_awaited_once()
        self.handler._log_request.assert_awaited_once()
        self.assertEqual(
            self.handler._log_request.await_args.kwargs["status_code"], status
        )

    async def test_limit_during_project_or_upload_stops_tool_submission(self):
        lb = self.handler.load_balancer
        self.request.mediaId = None
        self.request.image = base64.b64encode(_make_png(8, 8)).decode()
        for during_upload in (False, True):
            with self.subTest(during_upload=during_upload):
                self.client.upload_image.reset_mock()
                lb.is_token_quota_exhausted.side_effect = [False, True] if during_upload else [True]
                with self.assertRaises(HTTPException) as caught:
                    await routes.flow_decompose_image_layers(self.request, self.http)
                self.assertEqual(caught.exception.status_code, 503)
                self.assertTrue(lb.select_token.await_args.kwargs["skip_quota_exhausted"])
                self.assertEqual(self.client.upload_image.await_count, int(during_upload))
                self.client.decompose_image_layers.assert_not_awaited()

    async def test_write_failure_does_not_repeat_upload_or_decomposition(self):
        self.request.mediaId = None
        self.request.image = base64.b64encode(_make_png(40, 32)).decode()
        with patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(HTTPException) as raised:
                await routes.flow_decompose_image_layers(self.request, self.http)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertIn("local storage", raised.exception.detail)
        self.client.upload_image.assert_awaited_once()
        self.assert_one_submission(500)

    async def test_decode_failure_does_not_repeat_decomposition(self):
        self.download.return_value = b"invalid"
        with self.assertRaises(HTTPException) as raised:
            await routes.flow_decompose_image_layers(self.request, self.http)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn("decode", raised.exception.detail)
        self.assert_one_submission(502)

    async def test_upstream_denial_does_not_rotate_accounts(self):
        self.client.decompose_image_layers.side_effect = RuntimeError(
            "PERMISSION_DENIED"
        )
        with self.assertRaises(HTTPException) as raised:
            await routes.flow_decompose_image_layers(self.request, self.http)
        self.assertEqual(raised.exception.status_code, 403)
        self.download.assert_not_awaited()
        self.assert_one_submission(403)

    async def test_download_failure_is_explicit(self):
        self.download.return_value = None
        with self.assertRaises(HTTPException) as raised:
            await routes.flow_decompose_image_layers(self.request, self.http)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn("download", raised.exception.detail)
        self.assert_one_submission(502)

    async def test_layer_format_matches_file_and_archive(self):
        buf = io.BytesIO()
        Image.new("RGB", (8, 12)).save(buf, format="BMP")
        self.download.return_value = buf.getvalue()
        result = await routes.flow_decompose_image_layers(self.request, self.http)
        self.assert_one_submission(200)
        layer = result["layers"][0]
        self.assertEqual(layer["format"], "PNG")
        self.assertTrue(layer["local_url"].endswith(".png"))
        with Image.open(self.cache / layer["local_url"].split("/")[-1]) as img:
            self.assertEqual(img.format, "PNG")
        with zipfile.ZipFile(self.cache / result["zip_url"].split("/")[-1]) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            self.assertEqual(manifest, result["manifest"])
            self.assertEqual(manifest["source_media_id"], "source")
            self.assertTrue(
                zf.read(manifest["layers"][0]["file"]).startswith(b"\x89PNG")
            )

    async def test_empty_layers_have_consistent_fields(self):
        self.client.decompose_image_layers.return_value = {"layers": []}
        result = await routes.flow_decompose_image_layers(self.request, self.http)
        self.assert_one_submission(200)
        self.download.assert_not_awaited()
        self.assertIsNone(result["zip_url"])
        self.assertIsNone(result["composite_preview_url"])
        self.assertEqual(
            result["manifest"],
            {
                "source_media_id": "source",
                "layer_count": 0,
                "downloaded_count": 0,
                "composite_preview_url": None,
                "layers": [],
            },
        )

    async def test_partial_download_marks_missing_layer_in_manifest(self):
        self.client.decompose_image_layers.return_value["layers"].append(
            {"index": 1, "name": "fg", "url": "https://cdn.example/fg"}
        )
        self.download.side_effect = [_make_png(40, 32), None]
        result = await routes.flow_decompose_image_layers(self.request, self.http)
        self.assert_one_submission(200)
        manifest = result["manifest"]
        self.assertEqual(manifest["downloaded_count"], 1)
        self.assertEqual(manifest["layer_count"], 2)
        self.assertFalse(manifest["layers"][1]["downloaded"])
        self.assertNotIn("local_url", result["layers"][1])

    async def test_crop_write_failure_does_not_resubmit(self):
        request = routes.FlowMediaToolRequest(
            image="https://cdn.example/source", include_crops=True
        )
        with patch.object(Image.Image, "save", side_effect=OSError("disk full")):
            with self.assertRaises(HTTPException) as raised:
                await routes.flow_segment_image(request, self.http)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertIn("local storage", raised.exception.detail)
        self.client.upload_image.assert_awaited_once()
        self.client.segment_image.assert_awaited_once()
        self.handler.load_balancer.select_token.assert_awaited_once()
        self.handler._log_request.assert_awaited_once()

    async def test_segment_crops_reuse_downloaded_image(self):
        request = routes.FlowMediaToolRequest(
            image="https://cdn.example/source", include_crops=True
        )
        result = await routes.flow_segment_image(request, self.http)
        self.download.assert_awaited_once_with(request.image)
        self.client.upload_image.assert_awaited_once()
        self.client.segment_image.assert_awaited_once()
        self.assertEqual(result["mediaId"], "uploaded")
        self.assertEqual(result["segments"][0]["crop_width"], 20)
        self.assertEqual(result["segments"][0]["crop_height"], 16)
        self.assertTrue(
            result["segments"][0]["crop_url"].startswith("https://localhost/tmp/")
        )


if __name__ == "__main__":
    unittest.main()
