"""Account tier and model capability helpers."""

from typing import Optional


PAYGATE_TIER_NOT_PAID = "PAYGATE_TIER_NOT_PAID"
PAYGATE_TIER_ONE = "PAYGATE_TIER_ONE"
PAYGATE_TIER_TWO = "PAYGATE_TIER_TWO"
PAYGATE_TIER_TIER1P5 = "PAYGATE_TIER_TIER1P5"

KNOWN_PAYGATE_TIERS = {
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TWO,
    PAYGATE_TIER_TIER1P5,
}

CONFIRMED_HIGH_PAYGATE_TIERS = {
    PAYGATE_TIER_TWO,
    PAYGATE_TIER_TIER1P5,
}


def normalize_user_paygate_tier(user_paygate_tier: Optional[str]) -> str:
    """Normalize an account tier, defaulting unknown values to free tier."""
    normalized = str(user_paygate_tier or "").strip().upper()
    if normalized == "PAYGATE_TIER_ONE_POINT_FIVE":
        return PAYGATE_TIER_TIER1P5
    if normalized in KNOWN_PAYGATE_TIERS:
        return normalized
    return PAYGATE_TIER_NOT_PAID


def canonicalize_paygate_tier(user_paygate_tier: Optional[str]) -> Optional[str]:
    """Trim and uppercase known paygate tiers while preserving None/unknown values."""
    cleaned = str(user_paygate_tier or "").strip()
    if not cleaned:
        return None
    upper = cleaned.upper()
    if upper == "PAYGATE_TIER_ONE_POINT_FIVE":
        return PAYGATE_TIER_TIER1P5
    if upper in KNOWN_PAYGATE_TIERS:
        return upper
    return cleaned


def preserve_confirmed_paygate_tier(
    existing_tier: Optional[str],
    incoming_tier: Optional[str],
) -> Optional[str]:
    """Keep a confirmed Ultra/TIER1P5 tier when nzlxg returns a lower synthetic tier."""
    existing_canonical = canonicalize_paygate_tier(existing_tier)
    incoming_canonical = canonicalize_paygate_tier(incoming_tier)
    if existing_canonical in CONFIRMED_HIGH_PAYGATE_TIERS:
        if incoming_canonical is None or (
            get_paygate_tier_rank(incoming_canonical)
            < get_paygate_tier_rank(existing_canonical)
        ):
            return existing_canonical
    return incoming_canonical


def get_paygate_tier_rank(user_paygate_tier: Optional[str]) -> int:
    """Map account tier to a comparable rank."""
    normalized = normalize_user_paygate_tier(user_paygate_tier)
    if normalized == PAYGATE_TIER_TIER1P5:
        return 3
    if normalized == PAYGATE_TIER_TWO:
        return 2
    if normalized == PAYGATE_TIER_ONE:
        return 1
    return 0


def get_paygate_tier_label(user_paygate_tier: Optional[str]) -> str:
    """Return a readable account tier label."""
    normalized = normalize_user_paygate_tier(user_paygate_tier)
    if normalized == PAYGATE_TIER_TIER1P5:
        return "Ultra"
    if normalized == PAYGATE_TIER_TWO:
        return "Ult"
    if normalized == PAYGATE_TIER_ONE:
        return "Plus"
    return "Free"


def get_required_paygate_tier_for_model(model_name: Optional[str]) -> str:
    """Infer the minimum required account tier from a model name."""
    normalized = (model_name or "").strip().lower()
    if not normalized:
        return PAYGATE_TIER_NOT_PAID

    if normalized.endswith("-8k") or normalized.endswith("_8k"):
        return PAYGATE_TIER_TIER1P5

    if (
        normalized.endswith("-4k")
        or normalized.endswith("_4k")
        or "_ultra" in normalized
    ):
        return PAYGATE_TIER_TWO

    if (
        normalized.endswith("_1080p")
        or normalized in {"gemini-flow-svg", "gemini-flow-layers"}
        or (
            "omni" in normalized
            and any(f"{seconds}s" in normalized for seconds in (11, 12, 13, 14, 15))
        )
    ):
        return PAYGATE_TIER_ONE

    return PAYGATE_TIER_NOT_PAID


def supports_model_for_tier(
    model_name: Optional[str], user_paygate_tier: Optional[str]
) -> bool:
    """Check whether the current account tier can use the given model."""
    required_tier = get_required_paygate_tier_for_model(model_name)
    return get_paygate_tier_rank(user_paygate_tier) >= get_paygate_tier_rank(
        required_tier
    )
