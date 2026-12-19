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
            "Flow Cookie 已失效或不完整，页面已跳转到 Google 登录",
            "Flow 登录认证失败：Google Cookie 已失效、不完整，或来自不同账号",
            "Flow 登录认证失败：登录态被重定向",
            "Google Cookie 已失效",
            "Flow Cookie 验证失败: HTTP 401",
            "cookie_expired",
        ]
        for case in fatal_cases:
            with self.subTest(fatal=case):
                self.assertTrue(is_fatal_session_auth_error(case))

        non_fatal_cases = [
            "",
            None,
            "HTTP Error 401: Unauthorized",
            "check_video_status failed: HTTP Error 401",
            "RPC failed: UNAUTHENTICATED",
            "rpc=nzlxg, code=401",
            "Flow 登录已失效，请重新同步 Google Cookies",
            "请重新同步 Google Cookies",
            "Flow Cookie 验证失败: HTTP 502",
            "Flow Cookie 验证失败: HTTP 429",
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
            stale_snapshot, "Flow Cookie 已失效或不完整，页面已跳转到 Google 登录"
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

    async def test_atomic_restore_cookie_expired_quarantine_sql_cases(self):
        # (a) Restores is_active=1 and clears ban_reason/banned_at for cookie_expired
        expired_id = await self.db.add_token(
            Token(
                st="frontend-sql-a",
                at="flow-frontend-cookie",
                email="sql-a@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        await self.db.update_token(
            expired_id,
            is_active=False,
            ban_reason="cookie_expired",
            banned_at=datetime.now(timezone.utc),
        )
        before_a = await self.db.get_token(expired_id)
        self.assertFalse(before_a.is_active)
        self.assertEqual(before_a.ban_reason, "cookie_expired")
        self.assertIsNotNone(before_a.banned_at)

        ok = await self.db.update_token_if_cookie_matches(
            expired_id,
            VALID_COOKIES,
            restore_cookie_expired_quarantine=True,
            google_cookies=FRESH_COOKIES,
            last_st_refresh_result="success",
        )
        self.assertTrue(ok)
        row_a = await self.db.get_token(expired_id)
        self.assertTrue(row_a.is_active)
        self.assertIsNone(row_a.ban_reason)
        self.assertIsNone(row_a.banned_at)
        self.assertEqual(row_a.google_cookies, FRESH_COOKIES)

        # (b) Does NOT overwrite 429_rate_limit ban
        rate_ban_at = datetime.now(timezone.utc)
        rate_id = await self.db.add_token(
            Token(
                st="frontend-sql-b",
                at="flow-frontend-cookie",
                email="sql-b@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        await self.db.update_token(
            rate_id,
            is_active=False,
            ban_reason="429_rate_limit",
            banned_at=rate_ban_at,
        )
        ok = await self.db.update_token_if_cookie_matches(
            rate_id,
            VALID_COOKIES,
            restore_cookie_expired_quarantine=True,
            google_cookies=FRESH_COOKIES,
            last_st_refresh_result="success",
        )
        self.assertTrue(ok)
        row_b = await self.db.get_token(rate_id)
        self.assertFalse(row_b.is_active)
        self.assertEqual(row_b.ban_reason, "429_rate_limit")
        self.assertIsNotNone(row_b.banned_at)
        self.assertEqual(row_b.google_cookies, FRESH_COOKIES)

        # (c) Does NOT overwrite manual admin disable (is_active=0, ban_reason=NULL)
        manual_id = await self.db.add_token(
            Token(
                st="frontend-sql-c",
                at="flow-frontend-cookie",
                email="sql-c@example.com",
                google_cookies=VALID_COOKIES,
                is_active=False,
            )
        )
        ok = await self.db.update_token_if_cookie_matches(
            manual_id,
            VALID_COOKIES,
            restore_cookie_expired_quarantine=True,
            google_cookies=FRESH_COOKIES,
            last_st_refresh_result="success",
        )
        self.assertTrue(ok)
        row_c = await self.db.get_token(manual_id)
        self.assertFalse(row_c.is_active)
        self.assertIsNone(row_c.ban_reason)
        self.assertIsNone(row_c.banned_at)
        self.assertEqual(row_c.google_cookies, FRESH_COOKIES)

        # (d) Rejects combining restore_cookie_expired_quarantine with explicit ban/active kwargs
        with self.assertRaises(ValueError):
            await self.db.update_token_if_cookie_matches(
                manual_id,
                FRESH_COOKIES,
                restore_cookie_expired_quarantine=True,
                is_active=True,
            )

    async def test_browser_fallback_atomic_restore_handles_concurrent_state_changes(self):
        # Case 1: Concurrent 429 ban during 45s browser fallback must NOT be overwritten
        rate_token_id = await self.db.add_token(
            Token(
                st="frontend-race-429",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="acct@example.com",
                login_account="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        rate_token = await self.db.get_token(rate_token_id)

        async def _browser_with_concurrent_429(*args, **kwargs):
            await self.manager.ban_token_for_429(rate_token_id)
            return {"google_cookies": FRESH_COOKIES, "email": "acct@example.com"}

        browser = MagicMock()
        browser.refresh_google_cookies = AsyncMock(side_effect=_browser_with_concurrent_429)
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
            new_st = await self.manager._try_refresh_st(rate_token_id, rate_token)

        self.assertIsNotNone(new_st)
        after_429 = await self.db.get_token(rate_token_id)
        self.assertFalse(after_429.is_active)
        self.assertEqual(after_429.ban_reason, "429_rate_limit")
        self.assertIsNotNone(after_429.banned_at)
        self.assertEqual(after_429.google_cookies, FRESH_COOKIES)

        # Case 2: Concurrent manual admin disable during fallback must NOT be overwritten
        await self.db.delete_token(rate_token_id)
        manual_token_id = await self.db.add_token(
            Token(
                st="frontend-race-manual",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="acct@example.com",
                login_account="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        manual_token = await self.db.get_token(manual_token_id)

        async def _browser_with_concurrent_manual_disable(*args, **kwargs):
            await self.db.update_token(
                manual_token_id, is_active=False, ban_reason=None, banned_at=None
            )
            return {"google_cookies": FRESH_COOKIES, "email": "acct@example.com"}

        browser.refresh_google_cookies = AsyncMock(
            side_effect=_browser_with_concurrent_manual_disable
        )
        with (
            patch(
                "src.services.protocol_login.protocol_loginer.login",
                AsyncMock(
                    return_value={
                        "success": False,
                        "error": "TimeoutError: read timed out",
                    }
                ),
            ),
            patch("src.services.token_manager.config") as mock_config,
            patch.object(
                BrowserCaptchaService, "get_instance", AsyncMock(return_value=browser)
            ),
        ):
            mock_config.captcha_method = "browser"
            new_st = await self.manager._try_refresh_st(manual_token_id, manual_token)

        self.assertIsNotNone(new_st)
        after_manual = await self.db.get_token(manual_token_id)
        self.assertFalse(after_manual.is_active)
        self.assertIsNone(after_manual.ban_reason)
        self.assertEqual(after_manual.google_cookies, FRESH_COOKIES)

        # Case 3: Concurrent live cookie_expired quarantine during fallback IS atomically restored
        await self.db.delete_token(manual_token_id)
        live_token_id = await self.db.add_token(
            Token(
                st="frontend-race-live",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=30),
                email="acct@example.com",
                login_account="acct@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        live_token = await self.db.get_token(live_token_id)

        async def _browser_with_concurrent_live_quarantine(*args, **kwargs):
            await self.manager.quarantine_expired_token(
                live_token_id,
                "Flow 登录认证失败：Google Cookie 已失效",
                expected_cookies=VALID_COOKIES,
            )
            return {"google_cookies": FRESH_COOKIES, "email": "acct@example.com"}

        browser.refresh_google_cookies = AsyncMock(
            side_effect=_browser_with_concurrent_live_quarantine
        )
        with (
            patch(
                "src.services.protocol_login.protocol_loginer.login",
                AsyncMock(
                    return_value={
                        "success": False,
                        "error": "TimeoutError: read timed out",
                    }
                ),
            ),
            patch("src.services.token_manager.config") as mock_config,
            patch.object(
                BrowserCaptchaService, "get_instance", AsyncMock(return_value=browser)
            ),
        ):
            mock_config.captcha_method = "browser"
            new_st = await self.manager._try_refresh_st(live_token_id, live_token)

        self.assertIsNotNone(new_st)
        after_live = await self.db.get_token(live_token_id)
        self.assertTrue(after_live.is_active)
        self.assertIsNone(after_live.ban_reason)
        self.assertIsNone(after_live.banned_at)
        self.assertEqual(after_live.google_cookies, FRESH_COOKIES)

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
                token_id,
                "Flow 登录认证失败：Google Cookie 已失效",
                expected_cookies=VALID_COOKIES,
            )
        )
        still_active = await self.db.get_token(token_id)
        self.assertTrue(still_active.is_active)
        self.assertTrue(self.manager._has_recent_at_validation(token_id))

        # Matching cookies quarantine cleanly
        self.assertTrue(
            await self.manager.quarantine_expired_token(
                token_id,
                "Flow 登录认证失败：Google Cookie 已失效",
                expected_cookies=FRESH_COOKIES,
            )
        )
        quarantined = await self.db.get_token(token_id)
        self.assertFalse(quarantined.is_active)
        self.assertIsNone(quarantined.at_expires)
        self.assertEqual(quarantined.ban_reason, "cookie_expired")
        self.assertIsNotNone(quarantined.banned_at)
        self.assertFalse(self.manager._has_recent_at_validation(token_id))

        # Legacy token without google_cookies is NEVER quarantined as cookie_expired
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
        self.assertFalse(
            await self.manager.quarantine_expired_token(
                legacy_id, "Flow 登录认证失败：Google Cookie 已失效"
            )
        )
        legacy = await self.db.get_token(legacy_id)
        self.assertTrue(legacy.is_active)
        self.assertIsNotNone(legacy.at_expires)
        self.assertIsNone(legacy.ban_reason)

    async def test_update_token_fresh_cookies_clears_ban_and_resets_errors(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-expired",
                at="flow-frontend-cookie",
                at_expires=None,
                email="expired@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        await self.db.update_token(
            token_id,
            is_active=False,
            ban_reason="cookie_expired",
            banned_at=datetime.now(timezone.utc),
        )
        before = await self.db.get_token(token_id)
        self.assertEqual(before.ban_reason, "cookie_expired")
        self.assertIsNotNone(before.banned_at)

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
        self.assertEqual(stats_after.error_count, 2)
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
                is_active=True,
            )
        )
        await self.db.update_token(
            token_id,
            is_active=False,
            ban_reason="cookie_expired",
            banned_at=datetime.now(timezone.utc),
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
        self.assertEqual(stats_after.error_count, 1)
        self.assertEqual(stats_after.consecutive_error_count, 0)

    async def test_update_token_unchanged_cookies_does_not_clear_quarantine_or_reset_errors(
        self,
    ):
        banned_at = datetime.now(timezone.utc)
        token_id = await self.db.add_token(
            Token(
                st="frontend-unchanged",
                at="flow-frontend-cookie",
                at_expires=None,
                email="unchanged@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        await self.db.update_token(
            token_id,
            is_active=False,
            ban_reason="cookie_expired",
            banned_at=banned_at,
        )
        await self.db.increment_error_count(token_id)
        await self.db.increment_error_count(token_id)

        # Simulated PUT edit re-submitting unchanged st/at/google_cookies + new remark/at_expires
        await self.manager.update_token(
            token_id=token_id,
            st="frontend-unchanged",
            at="flow-frontend-cookie",
            at_expires=datetime.now(timezone.utc) + timedelta(minutes=55),
            google_cookies=VALID_COOKIES,
            remark="edited-remark",
        )

        updated = await self.db.get_token(token_id)
        self.assertEqual(updated.remark, "edited-remark")
        self.assertFalse(updated.is_active)
        self.assertEqual(updated.ban_reason, "cookie_expired")
        self.assertIsNotNone(updated.banned_at)
        stats = await self.db.get_token_stats(token_id)
        self.assertEqual(stats.error_count, 2)
        self.assertEqual(stats.consecutive_error_count, 2)

        # Unrelated edit with google_cookies=None on a non-cookie ban also leaves ban intact
        manual_ban_id = await self.db.add_token(
            Token(
                st="frontend-custom-ban",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=55),
                email="custom-ban@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
            )
        )
        await self.db.update_token(
            manual_ban_id,
            is_active=False,
            ban_reason="manual_review",
            banned_at=banned_at,
        )
        await self.manager.update_token(
            token_id=manual_ban_id,
            st="frontend-custom-ban",
            at="flow-frontend-cookie",
            at_expires=datetime.now(timezone.utc) + timedelta(minutes=55),
            remark="still-banned",
        )
        still_banned = await self.db.get_token(manual_ban_id)
        self.assertFalse(still_banned.is_active)
        self.assertEqual(still_banned.ban_reason, "manual_review")
        self.assertIsNotNone(still_banned.banned_at)

    async def test_update_token_calls_reset_error_count_on_cookie_change(self):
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

        async def _raise_fatal(*args, **kwargs):
            if False:
                yield ""
            raise RuntimeError("Flow 登录认证失败：Google Cookie 已失效、不完整，或登录态被重定向")

        handler._handle_image_generation = _raise_fatal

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
        self.manager.record_error.assert_not_awaited()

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
        self.manager.record_error.assert_not_awaited()

    async def test_generation_handler_swallows_quarantine_db_error_safely(self):
        token_id = await self.db.add_token(
            Token(
                st="frontend-db-err",
                at="flow-frontend-cookie",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=40),
                email="dberr@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)
        self.manager.quarantine_expired_token = AsyncMock(
            side_effect=RuntimeError("database is locked")
        )

        async def _raise_fatal(*args, **kwargs):
            if False:
                yield ""
            raise RuntimeError("Flow 登录认证失败：Google Cookie 已失效")

        handler._handle_image_generation = _raise_fatal

        with patch("src.services.generation_handler.debug_logger.log_warning") as log_warning:
            chunks = [
                chunk
                async for chunk in handler.handle_generation(
                    "gemini-3.1-flash-image-landscape", "a ceramic mug", stream=False
                )
            ]

        self.assertEqual(len(chunks), 1)
        handler._log_request.assert_awaited()
        self.manager.record_error.assert_awaited_once_with(token_id)
        self.assertTrue(
            any("database is locked" in call.args[0] for call in log_warning.call_args_list)
        )

    async def test_generation_handler_skips_quarantine_for_at_401_and_non_token_errors(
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
            ("check_video_status failed: HTTP Error 401", True),
            ("Flow 登录已失效，请重新同步 Google Cookies", True),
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

    async def test_refresh_token_credentials_snapshot_updates_and_guards_edge_cases(
        self,
    ):
        handler = GenerationHandler.__new__(GenerationHandler)
        new_exp = datetime.now(timezone.utc) + timedelta(minutes=50)
        old_exp = datetime.now(timezone.utc) + timedelta(minutes=10)
        stale = SimpleNamespace(
            id=3,
            is_active=True,
            google_cookies=VALID_COOKIES,
            at="old-at",
            at_expires=old_exp,
        )
        fresh = SimpleNamespace(
            id=3,
            is_active=True,
            google_cookies=FRESH_COOKIES,
            at="new-at",
            at_expires=new_exp,
        )

        async def get_fresh(token_id):
            self.assertEqual(token_id, 3)
            return fresh

        handler.token_manager = SimpleNamespace(get_token=get_fresh)
        self.assertTrue(await handler._refresh_token_credentials_snapshot(stale))
        self.assertEqual(stale.google_cookies, FRESH_COOKIES)
        self.assertEqual(stale.at, "new-at")
        self.assertEqual(stale.at_expires, new_exp)

        # Unchanged credentials return False
        self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))

        # Inactive/quarantined token in DB must not overwrite in-flight snapshot
        quarantined = SimpleNamespace(
            id=3,
            is_active=False,
            google_cookies=VALID_COOKIES,
            at="bad-at",
            at_expires=None,
        )

        async def get_quarantined(_token_id):
            return quarantined

        handler.token_manager = SimpleNamespace(get_token=get_quarantined)
        self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))
        self.assertEqual(stale.google_cookies, FRESH_COOKIES)
        self.assertEqual(stale.at, "new-at")

        # Missing token returns False without mutation
        async def get_missing(_token_id):
            return None

        handler.token_manager = SimpleNamespace(get_token=get_missing)
        self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))
        self.assertEqual(stale.google_cookies, FRESH_COOKIES)

        # Exception from get_token is logged and returns False
        async def get_raises(_token_id):
            raise RuntimeError("sqlite busy")

        handler.token_manager = SimpleNamespace(get_token=get_raises)
        with patch("src.services.generation_handler.debug_logger.log_warning") as log_warning:
            self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))
        self.assertTrue(
            any("sqlite busy" in call.args[0] for call in log_warning.call_args_list)
        )

        # Missing token_manager, non-async get_token, or missing token.id returns False
        handler.token_manager = None
        self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))
        handler.token_manager = SimpleNamespace(get_token=lambda _id: fresh)
        self.assertFalse(await handler._refresh_token_credentials_snapshot(stale))
        handler.token_manager = SimpleNamespace(get_token=get_fresh)
        self.assertFalse(
            await handler._refresh_token_credentials_snapshot(SimpleNamespace(id=None))
        )

    async def test_handle_image_generation_refreshes_rotated_credentials_before_submit(
        self,
    ):
        old_exp = datetime.now(timezone.utc) + timedelta(minutes=15)
        new_exp = datetime.now(timezone.utc) + timedelta(minutes=55)
        token_id = await self.db.add_token(
            Token(
                st="frontend-rotate-img",
                at="initial-at",
                at_expires=old_exp,
                email="rotate-img@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)

        events = []

        async def _upload_with_midflight_rotation(*args, **kwargs):
            events.append(("upload", kwargs.get("google_cookies"), args[0]))
            # Simulate background cookie/AT rotation completing during upload
            await self.db.update_token(
                token_id,
                google_cookies=FRESH_COOKIES,
                at="rotated-at",
                at_expires=new_exp,
            )
            return "media-ref-1"

        async def _generate_image(**kwargs):
            events.append(("generate_image", kwargs.get("google_cookies"), kwargs.get("at")))
            return ({"media": []}, "sess-1", {})

        self.flow.upload_image = AsyncMock(side_effect=_upload_with_midflight_rotation)
        self.flow.generate_image = AsyncMock(side_effect=_generate_image)

        model_config = {
            "type": "image",
            "model_name": "NARWHAL",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        }
        chunks = [
            chunk
            async for chunk in handler._handle_image_generation(
                token=token,
                project_id="proj-live",
                model_config=model_config,
                prompt="a glass vase",
                images=[b"fake-image-bytes"],
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(
            events,
            [
                ("upload", VALID_COOKIES, "initial-at"),
                ("generate_image", FRESH_COOKIES, "rotated-at"),
            ],
        )
        self.assertEqual(token.google_cookies, FRESH_COOKIES)
        self.assertEqual(token.at, "rotated-at")

    async def test_handle_video_generation_refreshes_rotated_credentials_before_submit(
        self,
    ):
        old_exp = datetime.now(timezone.utc) + timedelta(minutes=15)
        new_exp = datetime.now(timezone.utc) + timedelta(minutes=55)
        token_id = await self.db.add_token(
            Token(
                st="frontend-rotate-vid",
                at="initial-vid-at",
                at_expires=old_exp,
                email="rotate-vid@example.com",
                google_cookies=VALID_COOKIES,
                is_active=True,
                current_project_id="proj-live",
            )
        )
        token = await self.db.get_token(token_id)
        handler = await self._make_generation_handler(token)

        events = []

        async def _upload_with_midflight_rotation(*args, **kwargs):
            events.append(("upload", kwargs.get("google_cookies"), args[0]))
            await self.db.update_token(
                token_id,
                google_cookies=FRESH_COOKIES,
                at="rotated-vid-at",
                at_expires=new_exp,
            )
            return "media-start-1"

        async def _generate_video_start_image(**kwargs):
            events.append(
                (
                    "generate_video_start_image",
                    kwargs.get("google_cookies"),
                    kwargs.get("at"),
                )
            )
            return {"operations": []}

        self.flow.upload_image = AsyncMock(side_effect=_upload_with_midflight_rotation)
        self.flow.generate_video_start_image = AsyncMock(
            side_effect=_generate_video_start_image
        )

        model_config = {
            "type": "video",
            "video_type": "i2v",
            "supports_images": True,
            "min_images": 1,
            "max_images": 2,
            "model_key": "veo_3_1_i2v_s_fast_fl",
            "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        }
        chunks = [
            chunk
            async for chunk in handler._handle_video_generation(
                token=token,
                project_id="proj-live",
                model_config=model_config,
                prompt="slow camera pan",
                images=[b"fake-frame-bytes"],
                stream=False,
            )
        ]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(
            events,
            [
                ("upload", VALID_COOKIES, "initial-vid-at"),
                ("generate_video_start_image", FRESH_COOKIES, "rotated-vid-at"),
            ],
        )
        self.assertEqual(token.google_cookies, FRESH_COOKIES)
        self.assertEqual(token.at, "rotated-vid-at")


if __name__ == "__main__":
    unittest.main()
