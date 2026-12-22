import asyncio
import tempfile
import unittest
import zipfile
from pathlib import Path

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
            self.assertTrue(res["svg_local_url"].startswith("http://localhost:8000/tmp/svg_"))
            self.assertTrue(res["zip_url"].startswith("http://localhost:8000/tmp/svg_"))
            zip_name = res["zip_url"].rsplit("/", 1)[-1]
            with zipfile.ZipFile(Path(tmp) / zip_name, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("output.svg", names)
                self.assertIn("layer_bg.png", names)


if __name__ == "__main__":
    unittest.main()
