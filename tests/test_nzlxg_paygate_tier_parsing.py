import asyncio
import unittest
from unittest.mock import AsyncMock

from src.core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
    canonicalize_paygate_tier,
    get_required_paygate_tier_for_model,
    normalize_user_paygate_tier,
    supports_model_for_tier,
)
from src.services.flow_current import (
    CurrentFlowClientMixin,
    _extract_nzlxg_next_refresh_at,
    _extract_nzlxg_paygate_tier,
)


class _DummyCurrentClient(CurrentFlowClientMixin):
    def __init__(self, payload):
        self._current_rpc = AsyncMock(return_value=payload)


class NzlxgPaygateTierParsingTests(unittest.TestCase):
    def test_extract_numeric_tier_codes(self):
        self.assertEqual(_extract_nzlxg_paygate_tier([1000, 1], 1000), PAYGATE_TIER_ONE)
        self.assertEqual(_extract_nzlxg_paygate_tier([25000, 2], 25000), PAYGATE_TIER_TWO)
        self.assertEqual(_extract_nzlxg_paygate_tier([0, 3], 0), PAYGATE_TIER_NOT_PAID)
        self.assertEqual(_extract_nzlxg_paygate_tier([25000, 8], 25000), PAYGATE_TIER_TIER1P5)

    def test_extract_string_tier_and_fallback(self):
        self.assertEqual(
            _extract_nzlxg_paygate_tier([1000, "paygate_tier_two"], 1000),
            PAYGATE_TIER_TWO,
        )
        self.assertEqual(_extract_nzlxg_paygate_tier([500], 500), PAYGATE_TIER_ONE)
        self.assertEqual(_extract_nzlxg_paygate_tier([0], 0), PAYGATE_TIER_NOT_PAID)
        self.assertEqual(_extract_nzlxg_paygate_tier([500, True], 500), PAYGATE_TIER_ONE)

    def test_extract_next_refresh_timestamp(self):
        self.assertEqual(
            _extract_nzlxg_next_refresh_at([25000, 2, None, None, None, None, [1767225600]]),
            1767225600,
        )
        self.assertEqual(
            _extract_nzlxg_next_refresh_at([25000, 2, None, None, None, None, 1767225600]),
            1767225600,
        )
        self.assertIsNone(_extract_nzlxg_next_refresh_at([25000, 2]))

    def test_get_credits_decodes_ultra_tier_and_refresh_time(self):
        client = _DummyCurrentClient([24800, 2, None, None, None, None, [1767225600]])
        result = asyncio.run(client.get_credits("at-dummy"))
        self.assertEqual(result["credits"], 24800)
        self.assertEqual(result["userPaygateTier"], PAYGATE_TIER_TWO)
        self.assertEqual(result["nextRefreshAt"], 1767225600)
        self.assertEqual(result["frontendRpc"], "nzlxg")

    def test_balance_tier_and_refresh_are_read_from_independent_fields(self):
        cases = [
            ([None, 8], 0, PAYGATE_TIER_TIER1P5),
            (["25000", 2], 25000, PAYGATE_TIER_TWO),
            ([25000, "8"], 25000, PAYGATE_TIER_TIER1P5),
            ([0, "PAYGATE_TIER_ONE_POINT_FIVE"], 0, PAYGATE_TIER_TIER1P5),
            ([False, True, 4000], 0, PAYGATE_TIER_NOT_PAID),
            (["", 3, 9], 0, PAYGATE_TIER_NOT_PAID),
            ([500, 99], 500, PAYGATE_TIER_ONE),
            ([], 0, PAYGATE_TIER_NOT_PAID),
        ]
        for payload, credits, tier in cases:
            with self.subTest(payload=payload):
                result = asyncio.run(_DummyCurrentClient(payload).get_credits())
                self.assertEqual(result["credits"], credits)
                self.assertEqual(result["userPaygateTier"], tier)
                self.assertIsNone(result["nextRefreshAt"])

    def test_refresh_timestamp_accepts_numeric_string_seconds(self):
        for slot in ("1767225600", ["1767225600", 123]):
            self.assertEqual(
                _extract_nzlxg_next_refresh_at([0, 3, None, None, None, None, slot]),
                1767225600,
            )

    def test_tier_alias_and_4k_entitlement(self):
        self.assertEqual(
            normalize_user_paygate_tier("PAYGATE_TIER_ONE_POINT_FIVE"),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            canonicalize_paygate_tier("paygate_tier_one_point_five"),
            PAYGATE_TIER_TIER1P5,
        )
        self.assertEqual(
            get_required_paygate_tier_for_model("gemini-3.1-flash-image-landscape-4k"),
            PAYGATE_TIER_TWO,
        )
        self.assertTrue(
            supports_model_for_tier("gemini-3.1-flash-image-landscape-4k", PAYGATE_TIER_TWO)
        )
        self.assertFalse(
            supports_model_for_tier("gemini-3.1-flash-image-landscape-4k", PAYGATE_TIER_ONE)
        )


if __name__ == "__main__":
    unittest.main()
