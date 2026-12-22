"""Tests for explicit Flow project selection and creation."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from src.api import routes
from src.core.database import Database
from src.core.model_resolver import extract_generation_extras
from src.core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
    GenerationConfigParam,
    Project,
    Token,
)
from src.services.generation_handler import GenerationHandler
from src.services.token_manager import TokenManager


class ProjectSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_project_listing_and_explicit_account_validation(self):
        with TemporaryDirectory() as directory:
            db = Database(db_path=str(Path(directory) / "projects.db"), pool_connections=False)
            await db.init_db()
            manager = TokenManager(db, SimpleNamespace())
            owner = await db.add_token(Token(st="one", email="one@example.com"))
            other = await db.add_token(Token(st="two", email="two@example.com"))
            for name, token_id, active in (
                ("campaign", owner, True), ("hidden", owner, False), ("other", other, True)
            ):
                await db.add_project(Project(
                    project_id=name, project_name=name, token_id=token_id, is_active=active
                ))
            await db.update_token(owner, current_project_id="campaign")
            self.assertEqual(len(await manager.list_token_projects()), 2)
            expected = [{"project_id": "campaign", "project_name": "campaign",
                         "token_id": owner, "is_current": True}]
            self.assertEqual(await manager.list_token_projects(owner), expected)
            await db.add_project(Project(
                project_id="duplicate", project_name="CAMPAIGN", token_id=other
            ))
            await db.update_token(other, is_active=False)
            self.assertEqual(await manager.list_token_projects(), expected)
            self.assertEqual(await manager.list_token_projects(other), [])
            selected = await manager.find_generation_project(None, " Campaign ")
            self.assertEqual(selected.project_id, "campaign")
            self.assertEqual(selected.token_id, owner)
            self.assertIsNone(await manager.find_generation_project(None, "other"))
            self.assertEqual(
                await manager.find_generation_project("campaign", None), selected
            )
            for project_id in ("unknown", "hidden", "duplicate"):
                with self.assertRaises(ValueError):
                    await manager.find_generation_project(project_id, "campaign")
                with self.assertRaises(ValueError):
                    await manager.resolve_or_create_project(owner, project_id=project_id)
            self.assertIsNone(await db.get_project_by_id("unknown"))
            self.assertEqual((await db.get_token(owner)).current_project_id, "campaign")
            with patch.object(routes, "generation_handler", SimpleNamespace(token_manager=manager)):
                for token_id, status in ((other, 409), (999, 404)):
                    with self.assertRaises(HTTPException) as error:
                        await routes.create_flow_project(
                            routes.FlowProjectCreateRequest(name="Brand", token_id=token_id)
                        )
                    self.assertEqual(error.exception.status_code, status)

    async def test_unknown_id_rejected_before_account_selection(self):
        db = SimpleNamespace(list_active_projects=AsyncMock(return_value=[]))
        handler = GenerationHandler.__new__(GenerationHandler)
        handler.flow_client = SimpleNamespace()
        handler.token_manager = TokenManager(db, handler.flow_client)
        handler.load_balancer = SimpleNamespace(select_token=AsyncMock())
        chunks = [
            chunk async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image", "logo",
                project_id_override="unknown", project_name_override="Campaign",
            )
        ]
        self.assertEqual(json.loads(chunks[-1])["error"]["status_code"], 400)
        db.list_active_projects.assert_awaited_once_with(project_id="unknown")
        handler.load_balancer.select_token.assert_not_awaited()

    def test_extract_generation_extras_project_id_and_name(self):
        gemini_req = GeminiGenerateContentRequest(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="logo")])],
            generationConfig=GenerationConfigParam(
                projectId="proj-abc", projectName="Brand Logos"
            ),
        )
        extras = extract_generation_extras(gemini_req)
        self.assertEqual(extras["project_id"], "proj-abc")
        self.assertEqual(extras["project_name"], "Brand Logos")

        openai_req = ChatCompletionRequest(
            model="gemini-3.1-flash-image",
            messages=[ChatMessage(role="user", content="logo")],
            project_name="My Campaign",
        )
        extras2 = extract_generation_extras(openai_req)
        self.assertIsNone(extras2["project_id"])
        self.assertEqual(extras2["project_name"], "My Campaign")

    async def test_create_reuses_project_on_its_own_account(self):
        owner = SimpleNamespace(id=7)
        manager = SimpleNamespace(
            find_generation_project=AsyncMock(return_value=SimpleNamespace(token_id=7)),
            resolve_or_create_project=AsyncMock(return_value=("existing", "Brand", False)),
        )
        balancer = SimpleNamespace(select_token=AsyncMock(return_value=owner))
        handler = SimpleNamespace(token_manager=manager, load_balancer=balancer)
        with patch.object(routes, "_ensure_generation_handler", return_value=handler):
            result = await routes.create_flow_project(routes.FlowProjectCreateRequest(name="Brand"))
        balancer.select_token.assert_awaited_once_with(
            for_image_generation=True, required_token_id=7
        )
        self.assertEqual(result["token_id"], 7)
        self.assertFalse(result["created"])

    async def test_failed_project_insert_does_not_change_current_project(self):
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=SimpleNamespace(
                id=7, is_active=True, st="st-1", google_cookies=None
            )),
            get_projects_by_token=AsyncMock(return_value=[]),
            add_project=AsyncMock(side_effect=RuntimeError("write failed")),
            update_token=AsyncMock(),
        )
        client = SimpleNamespace(create_project=AsyncMock(return_value="new"))
        manager = TokenManager(db=db, flow_client=client)
        with self.assertRaisesRegex(RuntimeError, "write failed"):
            await manager.resolve_or_create_project(7, project_name="Brand")
        db.update_token.assert_not_awaited()

    async def test_ambiguous_project_name_requires_id(self):
        db = SimpleNamespace(list_active_projects=AsyncMock(return_value=[
            dict(project_id=pid, token_id=owner, project_name="Campaign")
            for pid, owner in (("a", 1), ("b", 2))
        ]))
        manager = TokenManager(db=db, flow_client=None)
        with self.assertRaisesRegex(ValueError, "project_id"):
            await manager.find_generation_project(None, "campaign")

    async def test_resolve_or_create_project_reuses_and_creates_named_projects(self):
        existing_project = Project(
            id=1,
            project_id="existing-uuid-1",
            token_id=7,
            project_name="Brand Logos",
            is_active=True,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(
                return_value=SimpleNamespace(
                    id=7, is_active=True, st="st-1", google_cookies="SID=1", current_project_id=None
                )
            ),
            get_projects_by_token=AsyncMock(return_value=[existing_project]),
            add_project=AsyncMock(return_value=2),
            update_token=AsyncMock(),
        )
        flow_client = SimpleNamespace(
            create_project=AsyncMock(return_value="new-uuid-2")
        )
        tm = TokenManager(db=db, flow_client=flow_client)
        tm.persist_rotated_cookies = AsyncMock()

        # 1. Reuses existing project by name (case-insensitive)
        pid, pname, created = await tm.resolve_or_create_project(
            7, project_name="brand logos"
        )
        self.assertEqual((pid, pname, created), ("existing-uuid-1", "Brand Logos", False))
        flow_client.create_project.assert_not_called()

        # 2. Creates new project when name not found
        pid2, pname2, created2 = await tm.resolve_or_create_project(
            7, project_name="YouTube Thumbnails"
        )
        self.assertEqual((pid2, pname2, created2), ("new-uuid-2", "YouTube Thumbnails", True))
        flow_client.create_project.assert_awaited_once()

        # 3. Uses explicit project_id without creating a new project on Flow
        flow_client.create_project.reset_mock()
        pid3, _, created3 = await tm.resolve_or_create_project(
            7, project_id="existing-uuid-1"
        )
        self.assertEqual((pid3, created3), ("existing-uuid-1", False))
        flow_client.create_project.assert_not_called()


if __name__ == "__main__":
    unittest.main()
