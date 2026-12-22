"""Tests for explicit Flow project selection and creation."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.core.model_resolver import extract_generation_extras
from src.core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
    GenerationConfigParam,
    Project,
)
from src.services.token_manager import TokenManager


class ProjectSelectionTests(unittest.IsolatedAsyncioTestCase):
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
        from src.api import routes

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
            get_token=AsyncMock(return_value=SimpleNamespace(id=7)),
            get_projects_by_token=AsyncMock(return_value=[]),
            add_project=AsyncMock(side_effect=RuntimeError("write failed")),
            update_token=AsyncMock(),
        )
        manager = TokenManager(db=db, flow_client=None)
        with self.assertRaisesRegex(RuntimeError, "write failed"):
            await manager.resolve_or_create_project(7, project_id="external")
        db.update_token.assert_not_awaited()

    async def test_ambiguous_project_name_requires_id(self):
        db = SimpleNamespace(get_active_projects_by_name=AsyncMock(return_value=[
            Project(project_id=pid, token_id=owner, project_name="Campaign")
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
                    id=7, st="st-1", google_cookies="SID=1", current_project_id=None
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
            7, project_id="custom-existing-flow-id"
        )
        self.assertEqual((pid3, created3), ("custom-existing-flow-id", False))
        flow_client.create_project.assert_not_called()


if __name__ == "__main__":
    unittest.main()
