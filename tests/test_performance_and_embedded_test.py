import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api import routes
from src.core.auth import verify_api_key_flexible
from src.core.database import Database
from src.core.i18n import I18nMiddleware, translate_message
from src.services.file_cache import FileCache
from src.services.flow_client import FlowClient
from src.services.generation_handler import MODEL_CONFIG, _known_video_model_keys


class DatabasePoolingTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_and_write_connections_are_pooled_and_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pooled.db"
            db = Database(str(db_path), pool_connections=True)
            await db.init_db()

            # Write connection is reused across consecutive writes
            async with db._connect(write=True) as conn1:
                id1 = id(conn1)
            async with db._connect(write=True) as conn2:
                self.assertEqual(id(conn2), id1)

            # Read connections are borrowed from and returned to pool
            async with db._connect() as r1:
                rid1 = id(r1)
            async with db._connect() as r2:
                self.assertEqual(id(r2), rid1)

            # Concurrent reads scale up and return to pool cleanly
            async def run_query():
                async with db._connect() as conn:
                    cur = await conn.execute("SELECT COUNT(*) FROM tokens")
                    return (await cur.fetchone())[0]

            counts = await asyncio.gather(*(run_query() for _ in range(8)))
            self.assertEqual(counts, [0] * 8)

            # WAL + performance PRAGMAs active
            async with db._connect() as conn:
                cur = await conn.execute("PRAGMA temp_store")
                temp_store = (await cur.fetchone())[0]
                self.assertEqual(temp_store, 2)  # MEMORY

            await db.close()
            self.assertIsNone(db._write_conn)
            self.assertIsNone(db._read_pool)


class FlowBootstrapCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_bootstrap_cache_hits_updates_xsrf_and_evicts_on_error(self):
        client = FlowClient(None)
        client._load_flow_frontend_bootstrap = AsyncMock(
            return_value='boq_labs-ai-sandbox-frontend_20261211.01_p0 {"FdrFJe":"999","SNlM0e":"AT-1"}'
        )
        client._make_text_request = AsyncMock(
            side_effect=[
                json.dumps([["wrb.fr", "ogiZ0b", json.dumps({"ok": 1})]]),
                json.dumps([["xsrf", "AT-2"]]),
                json.dumps([["wrb.fr", "ogiZ0b", json.dumps({"ok": 2})]]),
                json.dumps([["wrb.fr", "ogiZ0b", json.dumps({"ok": 3})]]),
                json.dumps([["er", "ogiZ0b", None, None, None, [5]]]),
            ]
        )
        pid = "01234567-89ab-cdef-0123-456789abcdef"

        # 1st call populates cache
        res1 = await client._call_flow_frontend_rpc("ogiZ0b", [1], "OSID=abc", 10, project_id=pid)
        self.assertEqual(res1, {"ok": 1})
        self.assertEqual(client._load_flow_frontend_bootstrap.await_count, 1)

        # 2nd call hits cache & refreshes AT via xsrf challenge
        res2 = await client._call_flow_frontend_rpc("ogiZ0b", [2], "OSID=abc", 10, project_id=pid)
        self.assertEqual(res2, {"ok": 2})
        self.assertEqual(client._load_flow_frontend_bootstrap.await_count, 1)

        # 3rd call uses updated AT-2 directly from cache
        res3 = await client._call_flow_frontend_rpc("ogiZ0b", [3], "OSID=abc", 10, project_id=pid)
        self.assertEqual(res3, {"ok": 3})
        self.assertEqual(client._load_flow_frontend_bootstrap.await_count, 1)
        last_body = client._make_text_request.call_args_list[-1].kwargs["raw_body"]
        self.assertIn("at=AT-2", last_body)

        # Error evicts cache entry
        with self.assertRaises(RuntimeError):
            await client._call_flow_frontend_rpc("ogiZ0b", [4], "OSID=abc", 10, project_id=pid)
        self.assertEqual(len(client._get_bootstrap_cache()), 0)


class CatalogI18nAndFileCachePerfTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_model_catalog_routes_and_known_video_keys(self):
        import types
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from src.core.model_resolver import resolve_model_name

        app = FastAPI()
        app.include_router(routes.router)
        app.add_middleware(I18nMiddleware)
        app.dependency_overrides[verify_api_key_flexible] = lambda: "k"
        test_client = TestClient(app)

        r1 = test_client.get("/v1/models")
        r2 = test_client.get("/v1beta/models")
        r3 = test_client.get("/models")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(len(r1.json()["data"]), 15)
        self.assertEqual(len(r2.json()["models"]), 15)
        self.assertEqual(len(r1.json()["data"]), len(routes._get_openai_model_catalog()))
        self.assertEqual(len(r2.json()["models"]), len(routes._get_gemini_model_catalog()))

        # Legacy suffixed SKUs stay hidden from public list yet still resolve on direct lookup
        r_legacy = test_client.get("/v1beta/models/gemini-3.1-flash-image-landscape-2k")
        self.assertEqual(r_legacy.status_code, 200)

        # Canonical models resolve cleanly via generationConfig params & image count
        self.assertEqual(
            resolve_model_name(
                "omni-1.2-flash",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="9:16", videoConfig=types.SimpleNamespace(durationSeconds=15))),
                model_config=MODEL_CONFIG,
            ),
            "omni-1.2-flash-15s-portrait",
        )
        self.assertEqual(
            resolve_model_name(
                "omni-1.2-flash-extend",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="16:9", durationSeconds=6)),
                model_config=MODEL_CONFIG,
            ),
            "omni-1.2-flash-extend-6s-landscape",
        )
        self.assertEqual(
            resolve_model_name(
                "veo-3.1-fast",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="9:16", videoConfig=types.SimpleNamespace(durationSeconds=4))),
                model_config=MODEL_CONFIG,
            ),
            "veo-3.1-fast-4s-portrait",
        )
        self.assertEqual(
            resolve_model_name(
                "veo-3.1-fast",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="16:9", durationSeconds=6)),
                model_config=MODEL_CONFIG,
                images=[b"img1"],
            ),
            "veo-3.1-fast-i2v-6s-landscape",
        )
        self.assertEqual(
            resolve_model_name(
                "veo-3.1-fast",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="9:16")),
                model_config=MODEL_CONFIG,
                images=[b"img1", b"img2", b"img3"],
            ),
            "veo-3.1-fast-r2v-8s-portrait",
        )
        self.assertEqual(
            resolve_model_name(
                "veo-3.1-fast-extend",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="9:16")),
                model_config=MODEL_CONFIG,
            ),
            "veo-3.1-fast-extend-8s-portrait",
        )
        self.assertEqual(
            resolve_model_name(
                "gemini-3.1-flash-image",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="21:9", imageSize="4K")),
                model_config=MODEL_CONFIG,
            ),
            "gemini-3.1-flash-image-ultrawide-4k",
        )
        self.assertEqual(
            resolve_model_name("nano-banana-3", model_config=MODEL_CONFIG),
            "gemini-3.1-flash-image-thinking-medium-landscape",
        )
        self.assertEqual(
            resolve_model_name(
                "nano-banana-3",
                types.SimpleNamespace(
                    generationConfig=types.SimpleNamespace(
                        aspectRatio="21:9",
                        imageSize="4K",
                        thinkingConfig=types.SimpleNamespace(thinkingLevel="HIGH"),
                    )
                ),
                model_config=MODEL_CONFIG,
            ),
            "gemini-3.1-flash-image-thinking-high-ultrawide-4k",
        )
        self.assertEqual(
            resolve_model_name(
                "nano-banana-3",
                types.SimpleNamespace(
                    generationConfig=types.SimpleNamespace(
                        thinkingConfig=types.SimpleNamespace(thinkingLevel="low"),
                    )
                ),
                model_config=MODEL_CONFIG,
            ),
            "gemini-3.1-flash-image-thinking-low-landscape",
        )
        self.assertEqual(
            resolve_model_name(
                "nano-banana-3",
                types.SimpleNamespace(
                    generationConfig=types.SimpleNamespace(
                        thinkingConfig=types.SimpleNamespace(thinkingLevel="minimal"),
                    )
                ),
                model_config=MODEL_CONFIG,
            ),
            "gemini-3.1-flash-image-landscape",
        )
        self.assertEqual(
            resolve_model_name(
                "gemini-3.0-pro-image",
                types.SimpleNamespace(generationConfig=types.SimpleNamespace(aspectRatio="9:16", imageSize="2K")),
                model_config=MODEL_CONFIG,
            ),
            "gemini-3.0-pro-image-portrait-2k",
        )
        self.assertEqual(
            resolve_model_name(
                "veo-3.1-quality",
                types.SimpleNamespace(
                    generationConfig=types.SimpleNamespace(
                        aspectRatio="9:16",
                        imageSize="4k",
                        videoConfig=types.SimpleNamespace(durationSeconds=6),
                    )
                ),
                model_config=MODEL_CONFIG,
            ),
            "veo_3_1_t2v_portrait_6s_4k",
        )

        self.assertEqual(translate_message("Invalid API key", "zh-CN"), "API Key 无效")
        self.assertIn("veo_3_1_t2v_fast", _known_video_model_keys())
        self.assertGreater(len(MODEL_CONFIG), 500)

    async def test_file_cache_async_write_and_lock_cleanup(self):
        import base64

        with tempfile.TemporaryDirectory() as tmpdir:
            fc = FileCache(cache_dir=tmpdir, default_timeout=0)
            b64 = base64.b64encode(b"hello-image").decode("ascii")
            fname = await fc.cache_base64_image(b64, "2K")
            self.assertEqual((Path(tmpdir) / fname).read_bytes(), b"hello-image")
            await fc.close()


class EmbeddedTestUiTests(unittest.TestCase):
    def test_manage_html_embeds_test_tab_with_auto_api_key_and_no_page_jump(self):
        root = Path(__file__).resolve().parents[1]
        manage_html = (root / "static" / "manage.html").read_text(encoding="utf-8")
        self.assertNotIn('href="/test"', manage_html)
        self.assertNotIn("/v1/models/aliases", manage_html)
        self.assertIn("switchTab('test')", manage_html)
        self.assertIn('id="panelTest"', manage_html)
        self.assertIn('id="testApiKey"', manage_html)
        self.assertIn('id="testDurationSeconds"', manage_html)
        self.assertIn("ensureTestApiKey", manage_html)
        self.assertIn("runEmbeddedTestGeneration", manage_html)
        self.assertIn("PAYGATE_TIER_TIER1P5", manage_html)

        test_html = (root / "static" / "test.html").read_text(encoding="utf-8")
        self.assertIn("/api/admin/config", test_html)


if __name__ == "__main__":
    unittest.main()
