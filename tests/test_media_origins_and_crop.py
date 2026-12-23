"""Offline image origin routing through the current client, SQLite and tool routes."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException

from src.api import routes
from src.core.database import Database
from src.core.models import Project, Token
from src.services.flow_client import FlowClient
from src.services.load_balancer import LoadBalancer
from src.services.token_manager import TokenManager


def image_url(media_id):
    return f"https://flow-content.google/image/{media_id}?size=original"


class MediaOriginsAndCropTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "flow.db")
        self.db = Database(self.path, pool_connections=True)
        self.addAsyncCleanup(self.db.close)
        await self.db.init_db()
        self.other = await self.db.add_token(Token(
            st="other", email="other@example.com", user_paygate_tier="PAYGATE_TIER_TWO"
        ))
        self.owner = await self.db.add_token(Token(
            st="owner", email="owner@example.com", user_paygate_tier="PAYGATE_TIER_TWO"
        ))
        self.project = str(uuid4())
        await self.db.add_project(Project(
            project_id=self.project, project_name="Campaign", token_id=self.owner
        ))
        self.client = self.make_client(self.db)

    def make_client(self, db):
        client = FlowClient(None, db)
        client._current_rpc = AsyncMock()
        client._frontend_cookie = AsyncMock()
        client._resolve_flow_frontend_cookie_storage = AsyncMock(return_value="offline")
        client._get_recaptcha_token = AsyncMock(return_value=("offline", None))
        client._notify_browser_captcha_request_finished = AsyncMock()
        client._get_runtime_config = lambda: SimpleNamespace(
            flow_max_retries=1, flow_image_request_timeout=90, upsample_timeout=90
        )
        return client

    def tool_handler(self, client):
        manager = TokenManager(client.db, client)
        manager.ensure_valid_token = AsyncMock(side_effect=lambda token: token)
        manager.ensure_project_exists = AsyncMock(return_value="unrelated")
        balancer = LoadBalancer(manager)
        balancer._check_extension_route = AsyncMock(return_value=(True, ""))
        return SimpleNamespace(flow_client=client, token_manager=manager, load_balancer=balancer)

    async def generate(self, ids):
        self.client._current_rpc.return_value = [[[mid, image_url(mid)] for mid in ids]]
        result, _, _ = await self.client.generate_image(
            "offline", self.project, "apple", "BELUGA", "IMAGE_ASPECT_RATIO_LANDSCAPE",
            token_id=self.owner, image_count=len(ids),
        )
        self.assertEqual([item["name"] for item in result["media"]], ids)

    async def test_upload_generate_upsample_and_crop_survive_restart(self):
        uploaded, first, second, upscaled, cropped = [str(uuid4()) for _ in range(5)]
        self.client._current_rpc.return_value = [image_url(uploaded)]
        self.assertEqual(await self.client.upload_image(
            "offline", b"\x89PNG\r\n\x1a\n", project_id=self.project, token_id=self.owner
        ), uploaded)
        await self.generate([first, second])
        self.client._current_rpc.return_value = [[upscaled, image_url(upscaled)]]
        self.assertEqual(await self.client.upsample_image(
            "offline", self.project, second, token_id=self.owner
        ), image_url(upscaled))

        await self.db.close()
        reopened = Database(self.path, pool_connections=True)
        self.addAsyncCleanup(reopened.close)
        client = self.make_client(reopened)
        handler = self.tool_handler(client)
        client._current_rpc.side_effect = [
            [[cropped]], [image_url(cropped), self.project],
        ]
        with patch.object(routes, "generation_handler", handler):
            result = await routes.flow_crop_image(routes.FlowCropRequest(
                mediaId=upscaled, top=0.1, left=0.2, bottom=0.8, right=0.9
            ))
        self.assertEqual(result["mediaId"], cropped)
        self.assertEqual(result["url"], image_url(cropped))
        self.assertEqual(result["frontendRpc"], "sAVZzc+as29s")
        crop_call = client._current_rpc.await_args_list[0].kwargs
        self.assertEqual(crop_call["token_id"], self.owner)
        self.assertEqual(crop_call["project_id"], self.project)
        self.assertEqual(crop_call["argument"][3], [0.1, 0.2, 0.8, 0.9])
        handler.token_manager.ensure_project_exists.assert_not_awaited()
        for media_id, source in (
            (uploaded, "upload"), (first, "generate"), (second, "generate"),
            (upscaled, "upsample"), (cropped, "crop"),
        ):
            origin = await reopened.get_media_origin(media_id)
            self.assertEqual(origin["token_id"], self.owner)
            self.assertEqual(origin["project_id"], self.project)
            self.assertEqual(origin["source"], source)

    async def test_async_upsample_records_result_not_operation(self):
        source, operation, upscaled = [str(uuid4()) for _ in range(3)]
        self.client._current_rpc.side_effect = [
            [operation], [image_url(upscaled), self.project],
        ]
        url = await self.client.upsample_image(
            "offline", self.project, source, target_resolution="8K", token_id=self.owner
        )
        self.assertEqual(url, image_url(upscaled))
        self.assertIsNone(await self.db.get_media_origin(operation))
        self.assertEqual((await self.db.get_media_origin(upscaled))["source"], "upsample")

    async def test_ineligible_owner_never_falls_back_to_other_account(self):
        media_id = str(uuid4())
        await self.generate([media_id])
        self.client._current_rpc.reset_mock()
        handler = self.tool_handler(self.client)
        with patch.object(routes, "generation_handler", handler):
            for fields, status in (
                ({"image_enabled": False}, 503),
                ({"is_active": False}, 409),
            ):
                await self.db.update_token(self.owner, **fields)
                with self.assertRaises(HTTPException) as error:
                    await routes.flow_crop_image(routes.FlowCropRequest(mediaId=media_id))
                self.assertEqual(error.exception.status_code, status)
        self.client._current_rpc.assert_not_awaited()
        handler.token_manager.ensure_valid_token.assert_not_awaited()

    async def test_unexpected_account_selection_stops_before_dispatch(self):
        media_id = str(uuid4())
        await self.db.save_media_origin(media_id, self.owner, self.project)
        handler = self.tool_handler(self.client)
        handler.load_balancer.select_token = AsyncMock(return_value=await self.db.get_token(self.other))
        with patch.object(routes, "generation_handler", handler):
            with self.assertRaises(HTTPException) as error:
                await routes.flow_crop_image(routes.FlowCropRequest(mediaId=media_id))
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(handler.load_balancer.select_token.await_args.kwargs["required_token_id"], self.owner)
        self.client._current_rpc.assert_not_awaited()

    async def test_wrong_owner_and_disabled_project_rejected(self):
        handler = self.tool_handler(self.client)
        with patch.object(routes, "generation_handler", handler):
            for active, owner in ((True, self.other), (False, self.owner)):
                project_id, media_id = str(uuid4()), str(uuid4())
                await self.db.add_project(Project(
                    project_id=project_id, project_name="Other", token_id=owner, is_active=active
                ))
                await self.db.save_media_origin(media_id, self.owner, project_id)
                with self.assertRaises(HTTPException) as error:
                    await routes.flow_crop_image(routes.FlowCropRequest(mediaId=media_id))
                self.assertEqual(error.exception.status_code, 409)
        self.client._current_rpc.assert_not_awaited()
        handler.token_manager.ensure_valid_token.assert_not_awaited()

    async def test_save_failure_preserves_completed_results_and_cache(self):
        ids = [str(uuid4()), str(uuid4())]
        with patch.object(self.db, "save_media_origin", side_effect=OSError("disk full")):
            await self.generate(ids)
        self.client._current_rpc.assert_awaited_once()
        for media_id in ids:
            self.assertEqual((await self.client.lookup_media_origin(media_id))["token_id"], self.owner)

    async def test_lookup_failure_does_not_route_to_a_random_account(self):
        handler = self.tool_handler(self.client)
        with patch.object(routes, "generation_handler", handler), patch.object(
            self.db, "get_media_origin", side_effect=OSError("disk unavailable")
        ):
            with self.assertRaises(HTTPException) as error:
                await routes.flow_crop_image(routes.FlowCropRequest(mediaId="unresolved"))
        self.assertEqual(error.exception.status_code, 503)
        handler.token_manager.ensure_valid_token.assert_not_awaited()

    async def test_invalid_crop_bounds_are_rejected_before_dispatch(self):
        with self.assertRaises(HTTPException) as error:
            await routes.flow_crop_image(routes.FlowCropRequest(mediaId="image", top=0.5, bottom=0.2))
        self.assertEqual(error.exception.status_code, 400)
        with self.assertRaises(ValueError):
            await self.client.crop_image("offline", self.project, "image", 0.5, 0.0, 0.2, 1.0)
        self.client._current_rpc.assert_not_awaited()
