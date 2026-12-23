import asyncio
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote, unquote
from xml.etree import ElementTree as ET

from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.staticfiles import StaticFiles

from src.api import routes
from src.core.auth import verify_api_key_flexible

from src.services.flow_frontend import FlowFrontendMixin
from src.services.svg_export import embed_svg_rasters, postprocess_svg_result


class _DummyFrontend(FlowFrontendMixin):
    pass


class FlowSvgAppletAndExportTests(unittest.TestCase):
    def test_ny6mhc_argument_includes_svg_editor_applet_metadata(self):
        client = _DummyFrontend()
        arg = client._build_frontend_svg_generation_argument(
            project_id="proj-123",
            prompt="minimalist mountain logo",
            recaptcha_token="tok-abc",
            aspect_ratio="IMAGE_ASPECT_RATIO_LANDSCAPE",
            source_media_id="src-1",
            reference_media_ids=["ref-2"],
        )
        self.assertEqual(len(arg), 11)
        self.assertEqual(arg[0], "minimalist mountain logo")
        self.assertEqual(
            arg[6],
            [
                None,
                None,
                [
                    FlowFrontendMixin.SVG_EDITOR_APPLET_ID,
                    None,
                    FlowFrontendMixin.SVG_EDITOR_APPLET_VERSION,
                ],
            ],
        )
        self.assertEqual(
            arg[10],
            [
                ["src-1", None, None, None, 2],
                ["ref-2", None, None, None, 1],
            ],
        )

    def test_ny6mhc_argument_without_refs_still_includes_applet_and_empty_refs(self):
        client = _DummyFrontend()
        arg = client._build_frontend_svg_generation_argument(
            project_id="proj-123",
            prompt="flat icon",
            recaptcha_token="tok-abc",
        )
        self.assertEqual(len(arg), 11)
        self.assertEqual(arg[6][2][0], FlowFrontendMixin.SVG_EDITOR_APPLET_ID)
        self.assertEqual(arg[10], [])

    def test_embed_svg_rasters_inlines_href_and_xlink_href(self):
        svg = '<svg><image href="bg.png"/><image xlink:href="https://example.com/fg.jpg"/></svg>'
        out = embed_svg_rasters(
            svg,
            {
                "bg.png": ("image/png", b"PNGDATA"),
                "https://example.com/fg.jpg": ("image/jpeg", b"JPGDATA"),
            },
        )
        self.assertIn('href="data:image/png;base64,', out)
        self.assertIn('xlink:href="data:image/jpeg;base64,', out)

    def test_postprocess_svg_result_download_local_and_embed_zip(self):
        async def _fake_dl(url: str):
            return b"FAKEPNG" if "bg" in url else None

        with tempfile.TemporaryDirectory() as tmp:
            res = asyncio.run(
                postprocess_svg_result(
                    {
                        "svg": '<svg><image href="layer_bg.png"/></svg>',
                        "layers": [
                            {
                                "name": "layer_bg.png",
                                "url": "https://example.com/bg.png",
                                "mimeType": "image/png",
                            }
                        ],
                    },
                    embed=True,
                    download_local=True,
                    downloader=_fake_dl,
                    cache_dir=Path(tmp),
                    base_url="http://localhost:8000",
                )
            )
            self.assertTrue(res["embedded"])
            self.assertIn("data:image/png;base64,", res["svg"])
            self.assertTrue(
                res["svg_local_url"].startswith("http://localhost:8000/tmp/svg_")
            )
            self.assertTrue(res["zip_url"].startswith("http://localhost:8000/tmp/svg_"))
            zip_name = res["zip_url"].rsplit("/", 1)[-1]
            with zipfile.ZipFile(Path(tmp) / zip_name, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("output.svg", names)
                self.assertIn("layer_bg.png", names)

    def test_vector_only_export_is_complete_without_embedding(self):
        svg = '<svg><path d="M0 0 L10 10"/></svg>'
        for local, embed in ((True, False), (False, True), (True, True)):
            with (
                self.subTest(local=local, embed=embed),
                tempfile.TemporaryDirectory() as tmp,
            ):
                result = asyncio.run(
                    postprocess_svg_result(
                        {"svg": svg, "layers": []},
                        download_local=local,
                        embed=embed,
                        cache_dir=Path(tmp),
                    )
                )
                self.assertTrue(result["export_complete"])
                self.assertFalse(result["embedded"])
                self.assertEqual(result["svg"], svg)

    def test_local_and_zip_references_resolve_to_distinct_unicode_layers(self):
        names = ["前景/图 层.png", "背景/图 层.png", "其他/图_层.png"]
        layers = [
            {"name": name, "url": f"https://example.invalid/{i}"}
            for i, name in enumerate(names)
        ]
        svg = (
            '<svg xmlns:xlink="http://www.w3.org/1999/xlink">'
            + "".join(f'<image xlink:href="./{quote(name)}"/>' for name in names)
            + "</svg>"
        )

        async def download(url):
            return url.encode()

        def refs(text):
            return [
                unquote(next(iter(image.attrib.values())))
                for image in ET.fromstring(text)
            ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = asyncio.run(
                postprocess_svg_result(
                    {"svg": svg, "layers": layers},
                    download_local=True,
                    downloader=download,
                    cache_dir=root,
                )
            )
            self.assertTrue(result["export_complete"])
            self.assertFalse(result["embedded"])
            local = root / Path(result["svg_local_url"]).name
            self.assertEqual(local.read_text(encoding="utf-8"), result["svg"])
            expected = [layer["url"].encode() for layer in layers]
            local_refs = refs(result["svg"])
            app = FastAPI()
            app.mount("/tmp", StaticFiles(directory=root))
            with TestClient(app) as api:
                served = api.get(result["svg_local_url"])
                self.assertEqual(served.text, result["svg"])
                for image, content in zip(ET.fromstring(served.text), expected):
                    href = next(iter(image.attrib.values()))
                    self.assertEqual(api.get("/tmp/" + href).content, content)
                self.assertEqual(api.get(result["zip_url"]).status_code, 200)
            self.assertEqual(
                [unquote(Path(layer["local_url"]).name) for layer in layers], local_refs
            )
            self.assertEqual(
                [(root / ref).read_bytes() for ref in local_refs], expected
            )
            with zipfile.ZipFile(root / Path(result["zip_url"]).name) as archive:
                zip_refs = refs(archive.read("output.svg"))
                self.assertEqual(len(set(zip_refs)), len(names))
                self.assertEqual([archive.read(ref) for ref in zip_refs], expected)
                self.assertTrue(all("图" in ref for ref in zip_refs))

    def test_partial_failure_never_substitutes_another_layer_or_reports_success(self):
        async def download(url):
            if url == "failed":
                raise TimeoutError
            return b"only-first"

        for local in (True, False):
            with self.subTest(local=local), tempfile.TemporaryDirectory() as tmp:
                result = asyncio.run(
                    postprocess_svg_result(
                        {
                            "svg": '<svg><image href="a/bg.png"/><image href="b/bg.png"/></svg>',
                            "layers": [
                                {"name": "a/bg.png", "url": "ok"},
                                {"name": "b/bg.png", "url": "failed"},
                            ],
                        },
                        embed=True,
                        download_local=local,
                        downloader=download,
                        cache_dir=Path(tmp),
                    )
                )
                self.assertFalse(result["embedded"])
                self.assertFalse(result["export_complete"])
                self.assertEqual(
                    [layer["downloaded"] for layer in result["layers"]], [True, False]
                )
                self.assertEqual(result["svg"].count("data:image/png;base64,"), 1)
                self.assertIn('href="b/bg.png"', result["svg"])

    def test_no_matching_reference_does_not_count_as_embedding(self):
        svg = '<svg><a href="a.png"/><image href="#sprite"/><image href="other.png"/></svg>'
        result = asyncio.run(
            postprocess_svg_result(
                {"svg": svg, "layers": [{"name": "a.png", "url": "a"}]},
                embed=True,
                downloader=AsyncMock(return_value=b"image"),
            )
        )
        self.assertFalse(result["embedded"])
        self.assertFalse(result["export_complete"])
        self.assertEqual(result["svg"], svg)

    def test_export_route_resolves_missing_urls_and_uses_cache_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = FastAPI()
            app.include_router(routes.router)
            app.dependency_overrides[verify_api_key_flexible] = lambda: "offline"
            client = SimpleNamespace(
                generate_svg_layers=AsyncMock(
                    return_value={
                        "svg": '<svg><image href="图.png"/></svg>',
                        "layers": [{"name": "图.png", "mediaId": "layer-1"}],
                    }
                ),
                get_media=AsyncMock(
                    return_value={
                        "image": {
                            "generatedImage": {"fifeUrl": "https://example.invalid/a"}
                        }
                    }
                ),
            )
            handler = SimpleNamespace(
                flow_client=client,
                file_cache=SimpleNamespace(cache_dir=Path(tmp)),
                _get_base_url=Mock(return_value="https://cache.invalid"),
            )
            context = (handler, SimpleNamespace(at="offline", id=1), "project", None)
            with (
                patch.object(
                    routes,
                    "_prepare_flow_image_tool_context",
                    AsyncMock(return_value=context),
                ),
                patch.object(
                    routes, "retrieve_image_data", AsyncMock(return_value=b"image")
                ),
                TestClient(app) as api,
            ):
                response = api.post(
                    "/v1/flow/images/svg",
                    json={"prompt": "logo", "download_local": True, "embed": True},
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["embedded"])
            self.assertTrue(
                response.json()["zip_url"].startswith("https://cache.invalid/tmp/")
            )
            self.assertEqual(
                client.get_media.await_args.kwargs["project_id"], "project"
            )


if __name__ == "__main__":
    unittest.main()
