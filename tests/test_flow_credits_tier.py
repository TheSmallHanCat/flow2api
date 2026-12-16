"""Account tier from Flow's nzlxg credits reply.

The replies are the shape flow.google.com returns (Dec 2026); the first one is
a real Ultra account's reply. These tests run the real parser; nothing is
mocked.
"""

import unittest

from src.core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
    supports_model_for_tier,
)
from src.services.flow_current import parse_flow_credits_reply


ULTRA_REPLY = [9965, 8, 9, 3, None, 9965, [1799472973, 737000000]]


class FlowCreditsTierTests(unittest.TestCase):
    def test_ultra_reply_reads_tier1p5_and_credits(self):
        self.assertEqual(
            parse_flow_credits_reply(ULTRA_REPLY),
            {"credits": 9965, "userPaygateTier": PAYGATE_TIER_TIER1P5},
        )

    def test_ultra_account_can_use_4k_and_8k_images(self):
        tier = parse_flow_credits_reply(ULTRA_REPLY)["userPaygateTier"]
        for model in (
            "gemini-3.1-flash-image-thinking-medium-portrait-4k",
            "gemini-3.1-flash-image-portrait-8k",
        ):
            self.assertTrue(supports_model_for_tier(model, tier), model)

    def test_known_tier_numbers(self):
        cases = {
            1: PAYGATE_TIER_ONE,
            2: PAYGATE_TIER_TWO,
            3: PAYGATE_TIER_NOT_PAID,
            8: PAYGATE_TIER_TIER1P5,
        }
        for number, tier in cases.items():
            with self.subTest(number=number):
                reply = parse_flow_credits_reply([500, number])
                self.assertEqual(reply["userPaygateTier"], tier)

    def test_numeric_string_fields(self):
        self.assertEqual(
            parse_flow_credits_reply(["9965", "8"]),
            {"credits": 9965, "userPaygateTier": PAYGATE_TIER_TIER1P5},
        )

    def test_tier_number_is_not_read_as_credits(self):
        self.assertEqual(
            parse_flow_credits_reply([None, 8]),
            {"credits": 0, "userPaygateTier": PAYGATE_TIER_TIER1P5},
        )

    def test_unmapped_or_missing_tier_falls_back_to_credits_guess(self):
        cases = [
            ([500, 6], PAYGATE_TIER_ONE),
            ([500, True], PAYGATE_TIER_ONE),
            ([500], PAYGATE_TIER_ONE),
            ([0, 4], PAYGATE_TIER_NOT_PAID),
            ([], PAYGATE_TIER_NOT_PAID),
            (None, PAYGATE_TIER_NOT_PAID),
        ]
        for reply, tier in cases:
            with self.subTest(reply=reply):
                self.assertEqual(parse_flow_credits_reply(reply)["userPaygateTier"], tier)


if __name__ == "__main__":
    unittest.main()
