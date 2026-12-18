import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
)
from src.services.token_manager import TokenManager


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
        "google_cookies": '[{"name":"SID","value":"v1","domain":".google.com"}]',
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class PaygateTierPreservationTests(unittest.IsolatedAsyncioTestCase):
    def test_preserve_confirmed_high_tier_on_lower_or_none_incoming(self):
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_ONE
            ),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_NOT_PAID
            ),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TIER1P5, PAYGATE_TIER_ONE
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(PAYGATE_TIER_TWO, None),
            PAYGATE_TIER_TWO,
        )

    def test_allows_upgrade_and_standard_tier_updates(self):
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(
                PAYGATE_TIER_TWO, PAYGATE_TIER_TIER1P5
            ),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(
                PAYGATE_TIER_ONE, PAYGATE_TIER_NOT_PAID
            ),
            PAYGATE_TIER_NOT_PAID,
        )
        self.assertEqual(
            TokenManager._preserve_confirmed_paygate_tier(None, PAYGATE_TIER_ONE),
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
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db.update_token.assert_not_awaited()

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
            user_paygate_tier=PAYGATE_TIER_TIER1P5,
        )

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

        await tm.update_token(1, email="new@example.com")

        _, kwargs = db.update_token.call_args
        self.assertEqual(kwargs["email"], "new@example.com")
        self.assertIn("user_paygate_tier", kwargs)
        self.assertIsNone(kwargs["user_paygate_tier"])

    async def test_update_token_keeps_tier_when_identity_unchanged(self):
        tok = _make_token(
            email="same@example.com",
            login_account="same@example.com",
            user_paygate_tier=PAYGATE_TIER_TWO,
        )
        db = SimpleNamespace(
            get_token=AsyncMock(return_value=tok),
            get_token_by_email=AsyncMock(return_value=tok),
            update_token=AsyncMock(),
        )
        tm = TokenManager(db, Mock())

        await tm.update_token(1, email="same@example.com", remark="note")

        _, kwargs = db.update_token.call_args
        self.assertNotIn("user_paygate_tier", kwargs)


if __name__ == "__main__":
    unittest.main()
