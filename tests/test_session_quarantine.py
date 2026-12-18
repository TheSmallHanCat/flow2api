"""Unit tests for expired-session auto-quarantine and cookie replacement recovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.core.database import Database
from src.core.models import Token
from src.services.browser_captcha import BrowserCaptchaService
from src.services.generation_handler import GenerationHandler
from src.services.token_manager import TokenManager, is_fatal_session_auth_error

VALID_COOKIES = json.dumps(
    [
        {
            "name": "OSID",
            "value": "flow-osid-1",
            "domain": "flow.google.com",
            "hostOnly": True,
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
        {
            "name": "SID",
            "value": "google-sid-1",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
        },
        {
            "name": "__Secure-1PSID",
            "value": "google-1psid-1",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
    ]
)

FRESH_COOKIES = VALID_COOKIES.replace("flow-osid-1", "flow-osid-fresh")


class SessionQuarantineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(db_path=str(Path(self.temp.name) / "flow.db"))
        await self.db.init_db()
        self.flow = SimpleNamespace(
            FRONTEND_ACCESS_TOKEN="flow-frontend-cookie",
            get_request_fingerprint=MagicMock(return_value=None),
            _set_request_fingerprint=MagicMock(),
            get_updated_flow_cookies=MagicMock(side_effect=lambda c: c),
            st_to_at=AsyncMock(
                return_value={
                    "access_token": "flow-frontend-cookie",
                    "expires": (
                        datetime.now(timezone.utc) + timedelta(minutes=55)
                    ).isoformat(),
                    "user": {"email": "acct@example.com"},
                    "google_cookies": FRESH_COOKIES,
                }
            ),
            get_credits=AsyncMock(return_value={"credits": 1000}),
            create_project=AsyncMock(return_value="proj-1"),
            prefill_remote_browser_pool=AsyncMock(),
            _get_retry_reason=MagicMock(return_value=None),
            proxy_manager=None,
        )
        self.manager = TokenManager(self.db, self.flow)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    def test_is_fatal_session_auth_error_classification(self):
        fatal_cases = [
            "ValueError: Flow 页面未返回已登录账号，请重新同步 Google Cookies",
            "请重新同步 Google Cookies",
            "Flow Cookie 已失效或不完整，页面已跳转到 Google 登录",
            "Flow 登录认证失败",
            "Google Cookie 已失效",
            "cookie_expired",
            "RPC failed: UNAUTHENTICATED",
            "rpc=nzlxg, code=401",
            "HTTP Error 401: Unauthorized",
        ]
        for case in fatal_cases:
            with self.subTest(fatal=case):
                self.assertTrue(is_fatal_session_auth_error(case))

        non_fatal_cases = [
            "",
            None,
            "curl: (56) CONNECT tunnel failed, response 503",
            "TimeoutError: read timed out",
            "HTTP Error 500: Internal Server Error",
            "ConnectionResetError: peer closed connection",
        ]
        for case in non_fatal_cases:
            with self.subTest(non_fatal=case):
                self.assertFalse(is_fatal_session_auth_error(case))

    async def test_fatal_cookie_refresh_failure_quarantines_atomically(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-1",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=35),
                email="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        self.manager._mark_at_valid(token_id)
        self.assertTrue(self.manager._has_recent_at_validation(token_id))

        token = await self.db.get_token(token_id)
        await self.manager._record_cookie_refresh_failure(
            token, "ValueError: Flow 页面未返回已登录账号，请重新同步 Google Cookies"
        )

        updated = await self.db.get_token(token_id)
        self.assertFalse(updated.is_active)
        self.assertIsNone(updated.at_expires)
        self.assertEqual(updated.ban_reason, "cookie_expired")
        self.assertIsNotNone(updated.banned_at)
        self.assertIn("Flow 页面未返回已登录账号", updated.last_st_refresh_result)
        self.assertFalse(self.manager._has_recent_at_validation(token_id))

    async def test_fatal_refresh_failure_does_not_quarantine_concurrently_replaced_cookies(
        self,
    ):
        token_id = await self.db.add_token(
            Token(
                st="frontend-1",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=35),
                email="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        stale_snapshot = await self.db.get_token(token_id)

        await self.db.update_token(
            token_id,
            google_cookies=FRESH_COOKIES,
            last_st_refresh_result="pushed",
        )
        self.manager._mark_at_valid(token_id)

        await self.manager._record_cookie_refresh_failure(
            stale_snapshot, "HTTP Error 401: UNAUTHENTICATED"
        )

        current = await self.db.get_token(token_id)
        self.assertTrue(current.is_active)
        self.assertIsNotNone(current.at_expires)
        self.assertIsNone(current.ban_reason)
        self.assertIsNone(current.banned_at)
        self.assertEqual(current.last_st_refresh_result, "pushed")
        self.assertTrue(self.manager._has_recent_at_validation(token_id))

    async def test_non_fatal_refresh_failure_keeps_token_active(self):
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=40)
        token_id = await self.db.add_token(
            Token(
                st="frontend-transient",
                at="flow-frontend-cookie",
                at_expires=expires_at,
                email="transient@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        self.manager._mark_at_valid(token_id)

        token = await self.db.get_token(token_id)
        await self.manager._record_cookie_refresh_failure(
            token, "TimeoutError: read timed out"
        )

        updated = await self.db.get_token(token_id)
        self.assertTrue(updated.is_active)
        self.assertIsNotNone(updated.at_expires)
        self.assertIsNone(updated.ban_reason)
        self.assertIsNone(updated.banned_at)
        self.assertIn("TimeoutError", updated.last_st_refresh_result)
        self.assertTrue(self.manager._has_recent_at_validation(token_id))

    async def test_browser_fallback_rescue_restores_protocol_quarantined_token(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-rescue",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="acct@example.com",
                login_account="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        browser = MagicMock()
        browser.refresh_google_cookies = AsyncMock(
            return_value={"google_cookies": FRESH_COOKIES, "email": "acct@example.com"}
        )

        token = await self.db.get_token(token_id)
        with (
            patch(
                "src.services.protocol_login.protocol_loginer.login",
                AsyncMock(
                    return_value={
                        "success": False,
                        "error": "Flow Cookie 已失效或不完整，页面已跳转到 Google 登录",
                    }
                ),
            ),
            patch("src.services.token_manager.config") as mock_config,
            patch.object(
                BrowserCaptchaService, "get_instance", AsyncMock(return_value=browser)
            ),
        ):
            mock_config.captcha_method = "browser"
            new_st = await self.manager._try_refresh_st(token_id, token)

        self.assertIsNotNone(new_st)
        rescued = await self.db.get_token(token_id)
        self.assertTrue(rescued.is_active)
        self.assertIsNone(rescued.ban_reason)
        self.assertIsNone(rescued.banned_at)
        self.assertEqual(rescued.google_cookies, FRESH_COOKIES)
        self.assertEqual(rescued.last_st_refresh_result, "success")

    async def test_quarantine_expired_token_respects_cas_and_fallback(self):
        self.assertFalse(await self.manager.quarantine_expired_token(99999, "401"))

        token_id = await self.db.add_token(
            Token(
                st="frontend-cas",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="cas@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        self.manager._mark_at_valid(token_id)

        # Stale expected_cookies must NOT quarantine after newer cookies were stored
        await self.db.update_token(token_id, google_cookies=FRESH_COOKIES)
        self.assertFalse(
            await self.manager.quarantine_expired_token(
                token_id, "HTTP Error 401", expected_cookies=VALID_COOKIES
            )
        )
        still_active = await self.db.get_token(token_id)
        self.assertTrue(still_active.is_active)
        self.assertTrue(self.manager._has_recent_at_validation(token_id))

        # Matching cookies quarantine cleanly
        self.assertTrue(
            await self.manager.quarantine_expired_token(
                token_id, "HTTP Error 401", expected_cookies=FRESH_COOKIES
            )
        )
        quarantined = await self.db.get_token(token_id)
        self.assertFalse(quarantined.is_active)
        self.assertIsNone(quarantined.at_expires)
        self.assertEqual(quarantined.ban_reason, "cookie_expired")
        self.assertIsNotNone(quarantined.banned_at)
        self.assertFalse(self.manager._has_recent_at_validation(token_id))

        # Legacy token without google_cookies falls back to update_token
        legacy_id = await self.db.add_token(
            Token(
                st="legacy-st-only",
                at="legacy-at",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="legacy@example.com",
                google_cookies="",
                is_active=True,
            )
        )
        self.assertTrue(
            await self.manager.quarantine_expired_token(legacy_id, "UNAUTHENTICATED")
        )
        legacy = await self.db.get_token(legacy_id)
        self.assertFalse(legacy.is_active)
        self.assertIsNone(legacy.at_expires)
        self.assertEqual(legacy.ban_reason, "cookie_expired")

    async def test_update_token_fresh_cookies_clears_ban_and_resets_errors(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-expired",
                at="flow-frontend-cookie",
                at_expires=None,
                email="expired@example.com",
                google_cookies=VALID_COOKIES,
                is_active=False,
                ban_reason="cookie_expired",
                banned_at=datetime.now(timezone.utc),
            )
        )
        await self.db.increment_error_count(token_id)
        await self.db.increment_error_count(token_id)
        stats_before = await self.db.get_token_stats(token_id)
        self.assertEqual(stats_before.error_count, 2)
        self.assertEqual(stats_before.consecutive_error_count, 2)

        await self.manager.update_token(
            token_id=token_id,
            google_cookies=FRESH_COOKIES,
            at="flow-frontend-cookie",
            at_expires=datetime.now(timezone.utc) + timedelta(minutes=55),
        )

        updated = await self.db.get_token(token_id)
        self.assertTrue(updated.is_active)
        self.assertIsNone(updated.ban_reason)
        self.assertIsNone(updated.banned_at)
        self.assertEqual(updated.google_cookies, FRESH_COOKIES)

        stats_after = await self.db.get_token_stats(token_id)
        self.assertEqual(stats_after.error_count, 0)
        self.assertEqual(stats_after.consecutive_error_count, 0)

    async def test_update_token_without_auto_enable_still_clears_ban_and_resets_errors(
        self,
    ):
        token_id = await self.db.add_token(
            Token(
                st="frontend-expired-2",
                at="flow-frontend-cookie",
                at_expires=None,
                email="expired2@example.com",
                google_cookies=VALID_COOKIES,
                is_active=False,
                ban_reason="cookie_expired",
                banned_at=datetime.now(timezone.utc),
            )
        )
        await self.db.increment_error_count(token_id)

        await self.manager.update_token(
            token_id=token_id,
            google_cookies=FRESH_COOKIES,
            auto_enable_on_update=False,
        )

        updated = await self.db.get_token(token_id)
        self.assertFalse(updated.is_active)
        self.assertIsNone(updated.ban_reason)
        self.assertIsNone(updated.banned_at)
        stats_after = await self.db.get_token_stats(token_id)
        self.assertEqual(stats_after.error_count, 0)
        self.assertEqual(stats_after.consecutive_error_count, 0)

    async def test_update_token_tolerates_mock_db_without_reset_token_errors(self):
        mock_db = SimpleNamespace(
            get_token=AsyncMock(
                return_value=Token(
                    id=7,
                    st="frontend-old",
                    email="mock@example.com",
                    google_cookies=VALID_COOKIES,
                    is_active=False,
                    ban_reason="cookie_expired",
                )
            ),
            update_token=AsyncMock(),
            reset_error_count=AsyncMock(),
        )
        mgr = TokenManager(mock_db, self.flow)

        await mgr.update_token(token_id=7, google_cookies=FRESH_COOKIES)

        mock_db.update_token.assert_awaited_once()
        kwargs = mock_db.update_token.call_args.kwargs
        self.assertTrue(kwargs["is_active"])
        self.assertIsNone(kwargs["ban_reason"])
        self.assertIsNone(kwargs["banned_at"])
        mock_db.reset_error_count.assert_awaited_once_with(7)

    async def _make_generation_handler(self, token: Token) -> GenerationHandler:
        self.manager.ensure_valid_token = AsyncMock(return_value=token)
        self.manager.ensure_project_exists = AsyncMock(return_value="proj-live")
        self.manager.persist_rotated_cookies = AsyncMock(return_value=None)
        self.manager.record_error = AsyncMock()

        load_balancer = SimpleNamespace(
            select_token=AsyncMock(return_value=token),
            release_pending=AsyncMock(),
            clear_quota_cooldown=MagicMock(),
        )
        concurrency_manager = SimpleNamespace(
            acquire_image=AsyncMock(return_value=True),
            release_image=AsyncMock(),
            acquire_video=AsyncMock(return_value=True),
            release_video=AsyncMock(),
        )
        handler = GenerationHandler(
            self.flow,
            self.manager,
            load_balancer,
            self.db,
            concurrency_manager,
            proxy_manager=None,
        )
        handler._log_request = AsyncMock(return_value=1)
        handler._update_request_log_progress = AsyncMock()
        return handler

    async def test_generation_handler_quarantines_on_live_fatal_auth_exception(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-live",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=40),
                email="live@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)

        async def _raise_401(*args, **kwargs):
            if False:
                yield ""
            raise RuntimeError("HTTP Error 401: UNAUTHENTICATED")

        handler._handle_image_generation = _raise_401

        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-landscape", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)

        quarantined = await self.db.get_token(token_id)
        self.assertFalse(quarantined.is_active)
        self.assertIsNone(quarantined.at_expires)
        self.assertEqual(quarantined.ban_reason, "cookie_expired")
        self.assertIsNotNone(quarantined.banned_at)
        self.manager.record_error.assert_awaited_once_with(token_id)

    async def test_generation_handler_quarantines_on_unsuccessful_fatal_auth_result(
        self,
    ):
        token_id = await self.db.add_token(
            Token(
                st="frontend-live-result",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=40),
                email="live-res@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)

        async def _fail_with_result(
            *args, generation_result=None, **kwargs
        ):
            if generation_result is not None:
                generation_result["success"] = False
                generation_result["error_message"] = "Flow 登录认证失败: rpc=nzlxg, code=401"
            if False:
                yield ""

        handler._handle_image_generation = _fail_with_result

        chunks = [
            chunk
            async for chunk in handler.handle_generation(
                "gemini-3.1-flash-image-landscape", "a ceramic mug", stream=False
            )
        ]
        self.assertEqual(len(chunks), 1)

        quarantined = await self.db.get_token(token_id)
        self.assertFalse(quarantined.is_active)
        self.assertIsNone(quarantined.at_expires)
        self.assertEqual(quarantined.ban_reason, "cookie_expired")

    async def test_generation_handler_skips_quarantine_for_non_token_and_transient_errors(
        self,
    ):
        token_id = await self.db.add_token(
            Token(
                st="frontend-live-safe",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=40),
                email="safe@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)

        for err_msg, expect_record_error in (
            ("yescaptcha HTTP Error 401: invalid API key", False),
            ("HTTP Error 500: Internal Server Error", True),
        ):
            with self.subTest(error=err_msg):
                self.manager.record_error.reset_mock()

                async def _raise_err(*args, _msg=err_msg, **kwargs):
                    if False:
                        yield ""
                    raise RuntimeError(_msg)

                handler._handle_image_generation = _raise_err

                chunks = [
                    chunk
                    async for chunk in handler.handle_generation(
                        "gemini-3.1-flash-image-landscape", "a ceramic mug", stream=False
                    )
                ]
                self.assertEqual(len(chunks), 1)

                still_active = await self.db.get_token(token_id)
                self.assertTrue(still_active.is_active)
                self.assertIsNotNone(still_active.at_expires)
                self.assertIsNone(still_active.ban_reason)
                if expect_record_error:
                    self.manager.record_error.assert_awaited_once_with(token_id)
                else:
                    self.manager.record_error.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
