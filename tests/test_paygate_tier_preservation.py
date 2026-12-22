import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
    normalize_user_paygate_tier,
    preserve_confirmed_paygate_tier,
)
from src.core.database import Database
from src.core.models import Token
from src.services.token_manager import TokenManager

COOKIES_V1 = json.dumps(
    [
        {
            "name": "OSID",
            "value": "session-v1",
            "domain": "flow.google.com",
            "hostOnly": True,
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
        {
            "name": "SID",
            "value": "sid-v1",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
        },
    ]
)
COOKIES_V2 = COOKIES_V1.replace("session-v1", "session-v2")


def _make_token(**overrides):
    defaults = {
        "id": 1,
        "email": "ultra@example.com",
        "login_account": "ultra@example.com",
        "name": "ultra",
        "st": "frontend-abc",
        "at": "at-token",
        "at_expires": datetime.now(timezone.utc) + timedelta(minutes=120),
        "is_active": True,
        "ban_reason": None,
        "credits": 25000,
        "user_paygate_tier": PAYGATE_TIER_TWO,
        "google_cookies": COOKIES_V1,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class PaygateTierPreservationTests(unittest.IsolatedAsyncioTestCase):
    def test_preserve_confirmed_high_tier_on_lower_or_none_incoming(self):
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_ONE
            ),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_NOT_PAID
            ),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TIER1P5, PAYGATE_TIER_ONE
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(PAYGATE_TIER_TWO, None),
            PAYGATE_TIER_TWO,
        )

    def test_preserve_handles_lowercase_and_whitespace_tiers(self):
        self.assertEqual(
            normalize_user_paygate_tier("  paygate_tier_two "),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                "  paygate_tier_two  ", "paygate_tier_one"
            ),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                "paygate_tier_tier1p5", "  paygate_tier_two "
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                "paygate_tier_two", "paygate_tier_tier1p5"
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                "paygate_tier_one", "  paygate_tier_not_paid "
            ),
            PAYGATE_TIER_NOT_PAID,
        )

    def test_allows_upgrade_and_standard_tier_updates(self):
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_TIER1P5
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(
                PAYGATE_TIER_ONE, PAYGATE_TIER_NOT_PAID
            ),
            PAYGATE_TIER_NOT_PAID,
        )
        self.assertEqual(
            preserve_confirmed_paygate_tier(None, PAYGATE_TIER_ONE),
            PAYGATE_TIER_ONE,
        )

    async def test_ensure_valid_token_preserves_ultra_and_uses_cookie_cas(self):
        tok = _make_token(user_paygate_tier=PAYGATE_TIER_TWO)
        db = SimpleNamespace(
            update_token_if_cookie_matches=AsyncMock(return_value=True),
            update_token=AsyncMock(),
            get_token=AsyncMock(return_value=tok),
        )
        flow_client = SimpleNamespace()
        tm = TokenManager(db, flow_client)
        tm._get_credits_for_token = AsyncMock(
            return_value={
                "credits": 23970,
                "userPaygateTier": PAYGATE_TIER_ONE,
                "frontendRpc": "nzlxg",
            }
        )
        tm.persist_rotated_cookies = AsyncMock()

        await tm.ensure_valid_token(tok)

        db.update_token_if_cookie_matches.assert_awaited_once_with(
            1,
            tok.google_cookies,
            credits=23970,
            user_paygate_tier=PAYGATE_TIER_ONE,
            preserve_confirmed_paygate_tier=True,
            expected_email=tok.email,
            expected_login_account=tok.login_account,
        )
        db.update_token.assert_not_awaited()

    async def test_ensure_valid_token_cas_mismatch_logs_warning_and_skips_side_effects(
        self,
    ):
        stale_tok = _make_token(credits=25000, user_paygate_tier=PAYGATE_TIER_TWO)
        fresh_tok = _make_token(
            email="swapped@example.com",
            login_account="swapped@example.com",
            credits=100,
            user_paygate_tier=None,
            google_cookies=COOKIES_V2,
        )
        db = SimpleNamespace(
            update_token_if_cookie_matches=AsyncMock(return_value=False),
            update_token=AsyncMock(),
            get_token=AsyncMock(return_value=fresh_tok),
        )
        tm = TokenManager(db, SimpleNamespace())
        tm._get_credits_for_token = AsyncMock(
            return_value={"credits": 24000, "userPaygateTier": PAYGATE_TIER_ONE}
        )
        tm.persist_rotated_cookies = AsyncMock()

        with patch("src.services.token_manager.debug_logger.log_warning") as warn_mock:
            result = await tm.ensure_valid_token(stale_tok)

        self.assertIs(result, fresh_tok)
        warn_mock.assert_called_once()
        tm.persist_rotated_cookies.assert_not_awaited()
        self.assertFalse(tm._has_recent_at_validation(stale_tok.id))

    async def test_refresh_credits_preserves_ultra_even_when_credits_zero(self):
        tok = _make_token(user_paygate_tier=PAYGATE_TIER_TIER1P5)
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            update_token_if_cookie_matches=AsyncMock(return_value=True),
            update_token=AsyncMock(),
        )
        flow_client = SimpleNamespace(
            get_credits=AsyncMock(
                return_value={
                    "credits": 0,
                    "userPaygateTier": PAYGATE_TIER_NOT_PAID,
                    "frontendRpc": "nzlxg",
                }
            )
        )
        tm = TokenManager(db, flow_client)
        tm.ensure_valid_token = AsyncMock(return_value=tok)
        tm.persist_rotated_cookies = AsyncMock()

        credits = await tm.refresh_credits(1)

        self.assertEqual(credits, 0)
        db.update_token_if_cookie_matches.assert_awaited_once_with(
            1,
            tok.google_cookies,
            credits=0,
            user_paygate_tier=PAYGATE_TIER_NOT_PAID,
            preserve_confirmed_paygate_tier=True,
            expected_email=tok.email,
            expected_login_account=tok.login_account,
        )

    async def test_refresh_credits_cas_mismatch_returns_latest_db_credits_or_none(self):
        stale_tok = _make_token(credits=25000, user_paygate_tier=PAYGATE_TIER_TWO)
        swapped_tok = _make_token(
            email="swapped@example.com",
            login_account="swapped@example.com",
            credits=321,
            user_paygate_tier=PAYGATE_TIER_ONE,
            google_cookies=COOKIES_V2,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(side_effect=[stale_tok, swapped_tok]),
            update_token_if_cookie_matches=AsyncMock(return_value=False),
            update_token=AsyncMock(),
        )
        flow_client = SimpleNamespace(
            get_credits=AsyncMock(
                return_value={"credits": 99999, "userPaygateTier": PAYGATE_TIER_ONE}
            )
        )
        tm = TokenManager(db, flow_client)
        tm.ensure_valid_token = AsyncMock(return_value=stale_tok)
        tm.persist_rotated_cookies = AsyncMock()

        with patch("src.services.token_manager.debug_logger.log_warning") as warn_mock:
            credits = await tm.refresh_credits(1)

        self.assertEqual(credits, 321)
        warn_mock.assert_called_once()
        tm.persist_rotated_cookies.assert_not_awaited()

        # When the token was concurrently deleted, return None rather than stale credits.
        db_deleted = SimpleNamespace(
            get_token=AsyncMock(side_effect=[stale_tok, None]),
            update_token_if_cookie_matches=AsyncMock(return_value=False),
            update_token=AsyncMock(),
        )
        tm_deleted = TokenManager(db_deleted, flow_client)
        tm_deleted.ensure_valid_token = AsyncMock(return_value=stale_tok)
        tm_deleted.persist_rotated_cookies = AsyncMock()

        with patch("src.services.token_manager.debug_logger.log_warning") as warn_mock2:
            credits_deleted = await tm_deleted.refresh_credits(1)

        self.assertIsNone(credits_deleted)
        warn_mock2.assert_called_once()
        tm_deleted.persist_rotated_cookies.assert_not_awaited()

    async def test_update_token_clears_tier_when_account_identity_changes(self):
        tok = _make_token(
            email="old@example.com",
            login_account="old@example.com",
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            get_token_by_email=AsyncMock(return_value=None),
            update_token=AsyncMock(),
        )
        tm = TokenManager(db, Mock())
        tm._mark_at_valid(1)

        await tm.update_token(1, email="new@example.com")

        _, kwargs = db.update_token.call_args
        self.assertEqual(kwargs["email"], "new@example.com")
        self.assertEqual(kwargs["credits"], 0)
        self.assertIn("user_paygate_tier", kwargs)
        self.assertIsNone(kwargs["user_paygate_tier"])
        self.assertFalse(tm._has_recent_at_validation(1))

    async def test_update_token_clears_tier_on_login_account_only_change(self):
        tok = _make_token(
            email="old@example.com",
            login_account="old@example.com",
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            get_token_by_email=AsyncMock(return_value=tok),
            update_token=AsyncMock(),
        )
        tm = TokenManager(db, Mock())

        await tm.update_token(1, login_account="other@example.com")

        _, kwargs = db.update_token.call_args
        self.assertEqual(kwargs["login_account"], "other@example.com")
        self.assertIn("user_paygate_tier", kwargs)
        self.assertIsNone(kwargs["user_paygate_tier"])

    async def test_update_token_preserves_tier_on_placeholder_to_real_email(self):
        tok = _make_token(
            email="account-deadbeef@flow.local",
            login_account="",
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            get_token_by_email=AsyncMock(return_value=None),
            update_token=AsyncMock(),
        )
        tm = TokenManager(db, Mock())

        await tm.update_token(
            1, email="real@example.com", login_account="real@example.com"
        )

        _, kwargs = db.update_token.call_args
        self.assertEqual(kwargs["email"], "real@example.com")
        self.assertEqual(kwargs["login_account"], "real@example.com")
        self.assertNotIn("user_paygate_tier", kwargs)

    async def test_update_token_keeps_tier_when_identity_unchanged_or_case_whitespace_only(
        self,
    ):
        tok = _make_token(
            email="Same@Example.com",
            login_account="Same@Example.com",
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            get_token_by_email=AsyncMock(return_value=tok),
            update_token=AsyncMock(),
        )
        tm = TokenManager(db, Mock())

        await tm.update_token(
            1,
            email="  same@example.com ",
            login_account="  SAME@EXAMPLE.COM  ",
            remark="note",
        )

        _, kwargs = db.update_token.call_args
        self.assertNotIn("user_paygate_tier", kwargs)


class PaygateTierDatabaseAtomicTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(db_path=self.temp.name + "/flow.db")
        await self.db.init_db()
        self.token_id = await self.db.add_token(
            Token(
                st="frontend-old",
                at="old-at",
                at_expires=datetime.now(timezone.utc) + timedelta(minutes=120),
                email="ultra@example.com",
                login_account="ultra@example.com",
                google_cookies=COOKIES_V1,
                credits=25000,
                user_paygate_tier=PAYGATE_TIER_TWO,
                protocol_mode="session",
            )
        )
        self.flow = MagicMock()
        self.flow.FRONTEND_ACCESS_TOKEN = "flow-frontend-cookie"
        self.flow.get_request_fingerprint.return_value = None
        self.flow.get_updated_flow_cookies.side_effect = lambda original: original
        self.manager = TokenManager(self.db, self.flow)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_atomic_sql_preservation_does_not_resurrect_tier_from_stale_snapshot(
        self,
    ):
        stale_snapshot = await self.db.get_token(self.token_id)
        self.assertEqual(stale_snapshot.user_paygate_tier, PAYGATE_TIER_TWO)

        # DB tier is reset to None while cookies and email stay unchanged.
        await self.db.update_token(self.token_id, user_paygate_tier=None)

        updated = await self.manager._update_token_credits_and_tier(
            stale_snapshot,
            credits=500,
            incoming_tier=PAYGATE_TIER_ONE,
        )
        self.assertTrue(updated)
        latest = await self.db.get_token(self.token_id)
        self.assertEqual(latest.credits, 500)
        self.assertEqual(latest.user_paygate_tier, PAYGATE_TIER_ONE)

    async def test_atomic_sql_preservation_keeps_concurrent_db_upgrade_against_stale_low_snapshot(
        self,
    ):
        await self.db.update_token(self.token_id, user_paygate_tier=PAYGATE_TIER_ONE)
        stale_low_snapshot = await self.db.get_token(self.token_id)

        # Concurrent upgrade sets lowercase TIER1P5 in DB.
        await self.db.update_token(
            self.token_id, user_paygate_tier="  paygate_tier_tier1p5  "
        )

        updated = await self.manager._update_token_credits_and_tier(
            stale_low_snapshot,
            credits=20000,
            incoming_tier="paygate_tier_one",
        )
        self.assertTrue(updated)
        latest = await self.db.get_token(self.token_id)
        self.assertEqual(latest.credits, 20000)
        self.assertEqual(latest.user_paygate_tier, PAYGATE_TIER_TIER1P5)

    async def test_concurrent_update_token_identity_reset_blocks_stale_refresh_write(
        self,
    ):
        stale_snapshot = await self.db.get_token(self.token_id)
        self.flow.get_credits = AsyncMock(
            return_value={
                "credits": 24500,
                "userPaygateTier": PAYGATE_TIER_TWO,
            }
        )

        async def swap_identity_mid_flight(*args, **kwargs):
            # Admin changes email WITHOUT changing cookies; update_token clears tier.
            await self.manager.update_token(self.token_id, email="new-account@example.com")
            return {"credits": 24500, "userPaygateTier": PAYGATE_TIER_TWO}

        self.flow.get_credits.side_effect = swap_identity_mid_flight

        result = await self.manager.ensure_valid_token(stale_snapshot)

        latest = await self.db.get_token(self.token_id)
        self.assertEqual(result.email, "new-account@example.com")
        self.assertEqual(latest.email, "new-account@example.com")
        self.assertIsNone(latest.user_paygate_tier)
        self.assertEqual(latest.credits, 0)

    async def test_do_refresh_at_cookie_cas_path_preserves_db_tier_and_respects_reset(
        self,
    ):
        # 1) Confirmed PAYGATE_TIER_TWO in DB is preserved on nzlxg PAYGATE_TIER_ONE.
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "new-at",
                "expires": "2027-01-01T00:00:00Z",
                "google_cookies": COOKIES_V2,
                "credits": 24100,
                "userPaygateTier": PAYGATE_TIER_ONE,
            }
        )
        self.flow.get_credits = AsyncMock(
            return_value={"credits": 24100, "userPaygateTier": PAYGATE_TIER_ONE}
        )
        token = await self.db.get_token(self.token_id)
        self.assertTrue(await self.manager._do_refresh_at(self.token_id, token.st, token))
        saved = await self.db.get_token(self.token_id)
        self.assertEqual(saved.google_cookies, COOKIES_V2)
        self.assertEqual(saved.credits, 24100)
        self.assertEqual(saved.user_paygate_tier, PAYGATE_TIER_TWO)

        # 2) If DB tier is reset to None mid-flight (same cookies), stale snapshot must not resurrect Ultra.
        stale_token = await self.db.get_token(self.token_id)
        cookies_v3 = COOKIES_V1.replace("session-v1", "session-v3")
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "new-at-3",
                "expires": "2027-01-02T00:00:00Z",
                "google_cookies": cookies_v3,
            }
        )

        async def reset_tier_during_verify(*args, **kwargs):
            await self.db.update_token(self.token_id, user_paygate_tier=None)
            return {"credits": 120, "userPaygateTier": PAYGATE_TIER_ONE}

        self.flow.get_credits = AsyncMock(side_effect=reset_tier_during_verify)
        self.assertTrue(
            await self.manager._do_refresh_at(
                self.token_id, stale_token.st, stale_token
            )
        )
        saved2 = await self.db.get_token(self.token_id)
        self.assertEqual(saved2.google_cookies, cookies_v3)
        self.assertEqual(saved2.credits, 120)
        self.assertEqual(saved2.user_paygate_tier, PAYGATE_TIER_ONE)

    async def test_do_refresh_at_non_cookie_fallback_preserves_db_tier_and_handles_reset(
        self,
    ):
        legacy_id = await self.db.add_token(
            Token(
                st="legacy-st",
                at="legacy-at",
                email="legacy@example.com",
                login_account="legacy@example.com",
                google_cookies="",
                credits=1000,
                user_paygate_tier=PAYGATE_TIER_TWO,
            )
        )
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "legacy-at-2",
                "expires": "2027-01-01T00:00:00Z",
            }
        )
        self.flow.get_credits = AsyncMock(
            return_value={"credits": 900, "userPaygateTier": PAYGATE_TIER_ONE}
        )

        legacy_token = await self.db.get_token(legacy_id)
        self.assertTrue(
            await self.manager._do_refresh_at(legacy_id, legacy_token.st, legacy_token)
        )
        saved = await self.db.get_token(legacy_id)
        self.assertEqual(saved.credits, 900)
        self.assertEqual(saved.user_paygate_tier, PAYGATE_TIER_TWO)

        # Mid-flight DB tier reset on non-cookie token must not be resurrected by stale snapshot.
        stale_legacy = await self.db.get_token(legacy_id)

        async def reset_legacy_tier(*args, **kwargs):
            await self.db.update_token(legacy_id, user_paygate_tier=None)
            return {"credits": 80, "userPaygateTier": PAYGATE_TIER_ONE}

        self.flow.get_credits = AsyncMock(side_effect=reset_legacy_tier)
        self.assertTrue(
            await self.manager._do_refresh_at(legacy_id, stale_legacy.st, stale_legacy)
        )
        saved2 = await self.db.get_token(legacy_id)
        self.assertEqual(saved2.credits, 80)
        self.assertEqual(saved2.user_paygate_tier, PAYGATE_TIER_ONE)

    async def test_account_switch_without_balance_clears_previous_credits(self):
        token = await self.db.get_token(self.token_id)
        self.flow.st_to_at = AsyncMock(return_value={
            "access_token": "flow-frontend-cookie",
            "expires": "2027-01-01T00:00:00Z",
        })
        await self.manager._save_refreshed_cookies(
            self.token_id, token,
            {"google_cookies": COOKIES_V2, "email": "new@example.com"},
        )
        saved = await self.db.get_token(self.token_id)
        self.assertEqual(saved.credits, 0)
        self.assertIsNone(saved.user_paygate_tier)

    async def test_save_refreshed_cookies_real_switch_resets_tier_even_when_tier_absent(
        self,
    ):
        token = await self.db.get_token(self.token_id)
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "flow-frontend-cookie",
                "expires": "2027-01-01T00:00:00Z",
                "credits": 50,
                # Intentionally omit userPaygateTier
            }
        )

        await self.manager._save_refreshed_cookies(
            self.token_id,
            token,
            {"google_cookies": COOKIES_V2, "email": "switched@example.com"},
        )

        saved = await self.db.get_token(self.token_id)
        self.assertEqual(saved.email, "switched@example.com")
        self.assertEqual(saved.login_account, "switched@example.com")
        self.assertEqual(saved.credits, 50)
        self.assertIsNone(saved.user_paygate_tier)

    async def test_save_refreshed_cookies_real_switch_applies_incoming_lower_tier(self):
        token = await self.db.get_token(self.token_id)
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "flow-frontend-cookie",
                "expires": "2027-01-01T00:00:00Z",
                "credits": 75,
                "userPaygateTier": "paygate_tier_one",
            }
        )

        await self.manager._save_refreshed_cookies(
            self.token_id,
            token,
            {"google_cookies": COOKIES_V2, "email": "other-plus@example.com"},
        )

        saved = await self.db.get_token(self.token_id)
        self.assertEqual(saved.email, "other-plus@example.com")
        self.assertEqual(saved.user_paygate_tier, PAYGATE_TIER_ONE)

    async def test_save_refreshed_cookies_placeholder_to_real_preserves_confirmed_high_tier(
        self,
    ):
        placeholder_id = await self.db.add_token(
            Token(
                st="frontend-ph",
                at="old-at",
                email="account-1234abcd@flow.local",
                login_account="",
                google_cookies=COOKIES_V1,
                credits=25000,
                user_paygate_tier=PAYGATE_TIER_TWO,
                protocol_mode="session",
            )
        )
        token = await self.db.get_token(placeholder_id)
        self.flow.st_to_at = AsyncMock(
            return_value={
                "access_token": "flow-frontend-cookie",
                "expires": "2027-01-01T00:00:00Z",
                "credits": 24800,
                "userPaygateTier": PAYGATE_TIER_ONE,
            }
        )

        await self.manager._save_refreshed_cookies(
            placeholder_id,
            token,
            {"google_cookies": COOKIES_V2, "email": "real-ultra@example.com"},
        )

        saved = await self.db.get_token(placeholder_id)
        self.assertEqual(saved.email, "real-ultra@example.com")
        self.assertEqual(saved.login_account, "real-ultra@example.com")
        self.assertEqual(saved.credits, 24800)
        self.assertEqual(saved.user_paygate_tier, PAYGATE_TIER_TWO)


if __name__ == "__main__":
    unittest.main()
