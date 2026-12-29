"""Generation handler for Flow2API"""

import asyncio
import base64
from collections import OrderedDict
import hashlib
import json
import math
import os
import re
import time
import weakref
from pathlib import Path
from typing import Optional, AsyncGenerator, List, Dict, Any, Tuple
from ..core.logger import debug_logger
from ..core.config import config
from ..core.monitoring import record_generation_result
from ..core.models import Task, RequestLog
from ..core.account_tiers import (
    PAYGATE_TIER_NOT_PAID,
    PAYGATE_TIER_ONE,
    PAYGATE_TIER_TIER1P5,
    get_paygate_tier_label,
    get_paygate_tier_rank,
    get_required_paygate_tier_for_model,
    normalize_user_paygate_tier,
    supports_model_for_tier,
)
from .file_cache import FileCache
from .flow_cookies import FlowCookieJar
from .flow_current import ImageResultError, is_content_policy_error

# media_id -> (token_id, project_id) of completed videos. Extend must run on the same account and project
# as the source clip, otherwise Google returns NOT_FOUND (code=[5]) when projects or tokens rotate.
_VIDEO_MEDIA_ORIGINS: Dict[str, Tuple[Optional[int], str]] = {}
_VIDEO_MEDIA_ORIGINS_MAX = 5000

# L1 LRU cache + singleflight table for uploaded reference images:
# (token_id, project_id, sha256) -> (media_id, updated_at)
_UPLOADED_IMAGE_CACHE: "OrderedDict[Tuple[int, str, str], Tuple[str, float]]" = (
    OrderedDict()
)
_UPLOADED_IMAGE_CACHE_MAX = 4000
_UPLOADED_IMAGE_CACHE_DEFAULT_TTL_SECONDS = 1800
_UPLOADED_IMAGE_INFLIGHT: Dict[Tuple[int, str, str], asyncio.Future] = {}
_SINGLEFLIGHT_OWNER_CANCELLED = object()
_UPLOAD_COOKIE_PERSIST_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[int, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _upload_image_digest(token, image_bytes: bytes) -> str:
    """Scope cached assets to the account even when a token row is reassigned."""
    digest = hashlib.sha256()
    for field in ("email", "login_account"):
        identity = str(getattr(token, field, None) or "").strip().casefold()
        digest.update(identity.encode("utf-8"))
        digest.update(b"\0")
    digest.update(image_bytes)
    return digest.hexdigest()


def _merge_upload_cookie_changes(original: str, updated: str, current: str) -> str:
    """Apply only this upload's changes to scopes untouched by earlier uploads."""

    def grouped(snapshot: str) -> dict:
        groups = {}
        for item in json.loads(FlowCookieJar(snapshot).export_storage()):
            key = (item["domain"], item["path"], item["name"])
            groups.setdefault(key, []).append(item)
        return groups

    base, incoming, merged = map(grouped, (original, updated, current))
    for key in base | incoming:
        if incoming.get(key) != base.get(key) and merged.get(key) == base.get(key):
            merged[key] = incoming.get(key, [])
    return json.dumps(
        [item for group in merged.values() for item in group],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _get_upload_cookie_persist_lock(token_id: int) -> asyncio.Lock:
    """Return a per-event-loop, per-token lock serializing rotated cookie CAS writes."""
    loop = asyncio.get_running_loop()
    loop_locks = _UPLOAD_COOKIE_PERSIST_LOCKS.get(loop)
    if loop_locks is None:
        loop_locks = {}
        _UPLOAD_COOKIE_PERSIST_LOCKS[loop] = loop_locks
    normalized_id = int(token_id)
    lock = loop_locks.get(normalized_id)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[normalized_id] = lock
    return lock


def evict_uploaded_image_cache_for_token(token_id: int) -> int:
    """Evict all L1 cached uploaded reference image entries belonging to token_id."""
    try:
        normalized_id = int(token_id)
    except (TypeError, ValueError):
        return 0
    stale_keys = [
        key for key in _UPLOADED_IMAGE_CACHE.keys() if key[0] == normalized_id
    ]
    for key in stale_keys:
        _UPLOADED_IMAGE_CACHE.pop(key, None)
    for loop_locks in list(_UPLOAD_COOKIE_PERSIST_LOCKS.values()):
        lock = loop_locks.get(normalized_id)
        if lock is not None and not lock.locked():
            loop_locks.pop(normalized_id, None)
    return len(stale_keys)


def evict_uploaded_image_cache_for_project(project_id: str) -> int:
    """Evict all L1 cached uploaded reference image entries belonging to project_id."""
    normalized_project_id = str(project_id or "").strip()
    if not normalized_project_id:
        return 0
    stale_keys = [
        key
        for key in _UPLOADED_IMAGE_CACHE.keys()
        if key[1] == normalized_project_id
    ]
    for key in stale_keys:
        _UPLOADED_IMAGE_CACHE.pop(key, None)
    return len(stale_keys)


_STALE_MEDIA_HTTP_EXCLUDE_RE = re.compile(r"\b(?:401|403|429)\b")
_STALE_MEDIA_GRPC_NOT_FOUND_RE = re.compile(r"code\s*=\s*\[\s*5(?:\b|,|\])")

_STALE_MEDIA_EXCLUDE_MARKERS: Tuple[str, ...] = (
    "unauthenticated",
    "unauthorized",
    "permission_denied",
    "permission denied",
    "invalid_credentials",
    "invalid_grant",
    "access token",
    "session expired",
    "token expired",
    "cookie",
    "quota",
    "public_error_user_quota_reached",
    "public_error_unusual_activity",
    "resource_exhausted",
    "too much traffic",
    "rate limit",
    "credit",
    "insufficient",
    "recaptcha",
    "captcha",
    "yescaptcha",
    "capsolver",
    "captcharun",
    "twocaptcha",
    "2captcha",
    "capmonster",
    "ezcaptcha",
    "打码",
    "deprecated_model_key",
    "flow_sdk_required",
    "model_requirement_mismatch",
    "outcome_unknown",
    "submission_uncertain",
)


def _get_upload_cache_ttl_seconds() -> int:
    raw = os.environ.get("FLOW2API_UPLOAD_CACHE_TTL_SECONDS")
    if raw is None or not str(raw).strip():
        return _UPLOADED_IMAGE_CACHE_DEFAULT_TTL_SECONDS
    try:
        value = int(str(raw).strip())
    except ValueError:
        return _UPLOADED_IMAGE_CACHE_DEFAULT_TTL_SECONDS
    return max(0, value)


def _get_upload_concurrency() -> int:
    raw = os.environ.get("FLOW2API_UPLOAD_CONCURRENCY")
    if raw is not None and str(raw).strip():
        try:
            value = int(str(raw).strip())
        except ValueError:
            return 4
        return max(1, min(8, value))
    return 4


def _is_non_retryable_submission_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return bool(
        getattr(exc, "outcome_unknown", False)
        or getattr(exc, "submission_uncertain", False)
        or is_content_policy_error(exc)
        or any(marker in text for marker in _STALE_MEDIA_EXCLUDE_MARKERS)
        or _STALE_MEDIA_HTTP_EXCLUDE_RE.search(text)
        or re.search(r"code\s*=\s*\[\s*(?:5\s*,|7\b|8\b|16\b)", text)
    )


def _is_stale_uploaded_media_error(exc: Exception) -> bool:
    """Require a missing media record or an explicitly invalid media ID."""
    if _is_non_retryable_submission_error(exc):
        return False
    text = str(exc).lower().replace("_", " ")
    return bool(
        re.search(r"\bmedia(?: id)? (?:not found|is missing)\b", text)
        or re.search(r"\bnot found: media [\w-]+ missing\b", text)
        or (
            "invalid argument" in text
            and re.search(r"\b(?:invalid media id|media id is invalid)\b", text)
        )
    )


def _video_poll_attempt_budget(
    timeout_seconds: float,
    poll_interval: float,
    *,
    upsample: bool = False,
) -> int:
    interval = max(0.1, float(poll_interval or 0))
    timeout = max(interval, float(timeout_seconds or 0))
    attempts = max(1, math.ceil(timeout / interval))
    return attempts * (3 if upsample else 1)


# 账号配额耗尽/风控时，单个请求最多尝试的账号数（含首个账号）
MAX_TOKEN_FAILOVER_ATTEMPTS = 6
# 其中因风控 (UNUSUAL_ACTIVITY) 失败的账号数上限：每次风控要耗费两轮打码，
# 而配额耗尽的账号会立即失败，不占用这部分额度
MAX_RISK_FAILOVER_ATTEMPTS = 3

QUOTA_EXHAUSTED_ERROR_MARKERS = (
    "public_error_per_model_daily_quota_reached",
    "per_model_daily_quota",
    "daily_quota_reached",
    "user_quota_reached",
)
PER_MODEL_DAILY_QUOTA_ERROR_MARKERS = (
    "public_error_per_model_daily_quota_reached",
    "per_model_daily_quota",
    "daily_quota_reached",
)


# Model configuration
MODEL_CONFIG = {
    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro)
    "gemini-3.0-pro-image-landscape": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
    },
    "gemini-3.0-pro-image-portrait": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
    },
    "gemini-3.0-pro-image-square": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
    },
    "gemini-3.0-pro-image-four-three": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
    },
    "gemini-3.0-pro-image-three-four": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
    },
    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro) 2K 放大版
    "gemini-3.0-pro-image-landscape-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.0-pro-image-portrait-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.0-pro-image-square-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.0-pro-image-four-three-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.0-pro-image-three-four-2k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    # 图片生成 - GEM_PIX_2 (Gemini 3.0 Pro) 4K 放大版
    "gemini-3.0-pro-image-landscape-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.0-pro-image-portrait-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.0-pro-image-square-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.0-pro-image-four-three-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.0-pro-image-three-four-4k": {
        "type": "image",
        "model_name": "GEM_PIX_2",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    # 图片生成 - BELUGA (Nano Banana 2.1)
    "gemini-3.1-flash-image-landscape": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
    },
    "gemini-3.1-flash-image-portrait": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
    },
    "gemini-3.1-flash-image-square": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
    },
    "gemini-3.1-flash-image-four-three": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
    },
    "gemini-3.1-flash-image-three-four": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
    },
    "gemini-3.1-flash-image-landscape-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.1-flash-image-portrait-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.1-flash-image-square-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.1-flash-image-four-three-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.1-flash-image-three-four-2k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_2K",
    },
    "gemini-3.1-flash-image-landscape-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.1-flash-image-portrait-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.1-flash-image-square-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_SQUARE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.1-flash-image-four-three-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    "gemini-3.1-flash-image-three-four-4k": {
        "type": "image",
        "model_name": "BELUGA",
        "aspect_ratio": "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR",
        "upsample": "UPSAMPLE_IMAGE_RESOLUTION_4K",
    },
    # ========== 文生视频 (T2V - Text to Video) ==========
    # 不支持上传图片，只使用文本提示词生成
    # veo_3_1_t2v_fast_portrait (竖屏)
    # 上游模型名: veo_3_1_t2v_fast_portrait
    "veo_3_1_t2v_fast_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    # veo_3_1_t2v_fast_landscape (横屏)
    # 上游模型名: veo_3_1_t2v_fast
    "veo_3_1_t2v_fast_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    # veo_3_1_t2v_fast_ultra (横竖屏)
    "veo_3_1_t2v_fast_portrait_ultra": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    "veo_3_1_t2v_fast_ultra": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    # veo_3_1_t2v_fast_ultra_relaxed (横竖屏)
    "veo_3_1_t2v_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    "veo_3_1_t2v_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    # veo_3_1_t2v (横竖屏)
    "veo_3_1_t2v_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    "veo_3_1_t2v_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
    },
    # veo_3_1_t2v_lite（横竖屏）
    "veo_3_1_t2v_lite_portrait": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    "veo_3_1_t2v_lite_landscape": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    # ========== 首尾帧模型 (I2V - Image to Video) ==========
    # 支持1-2张图片：1张作为首帧，2张作为首尾帧
    # veo_3_1_i2v_s_fast_fl (需要新增横竖屏)
    "veo_3_1_i2v_s_fast_portrait_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    "veo_3_1_i2v_s_fast_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    # veo_3_1_i2v_s_fast_ultra (横竖屏)
    "veo_3_1_i2v_s_fast_portrait_ultra_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    "veo_3_1_i2v_s_fast_ultra_fl": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    # veo_3_1_i2v_s_fast_ultra_relaxed (需要新增横竖屏)
    "veo_3_1_i2v_s_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    "veo_3_1_i2v_s_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    # veo_3_1_i2v_s (需要新增横竖屏)
    "veo_3_1_i2v_s_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    "veo_3_1_i2v_s_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
    },
    # veo_3_1_i2v_lite（横竖屏，仅首帧）
    "veo_3_1_i2v_lite_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 1,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    "veo_3_1_i2v_lite_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 1,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    # veo_3_1_interpolation_lite（横竖屏，首尾帧）
    "veo_3_1_interpolation_lite_portrait": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_interpolation_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 2,
        "max_images": 2,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    "veo_3_1_interpolation_lite_landscape": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_interpolation_lite",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 2,
        "max_images": 2,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
    },
    # ========== 多图生成 (R2V - Reference Images to Video) ==========
    # 当前上游协议最多支持 3 张参考图
    # veo_3_1_r2v_fast (横竖屏)
    "veo_3_1_r2v_fast_portrait": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    "veo_3_1_r2v_fast": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    # veo_3_1_r2v_fast_ultra (横竖屏)
    "veo_3_1_r2v_fast_portrait_ultra": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    "veo_3_1_r2v_fast_ultra": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    # veo_3_1_r2v_fast_ultra_relaxed (横竖屏)
    "veo_3_1_r2v_fast_portrait_ultra_relaxed": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    "veo_3_1_r2v_fast_ultra_relaxed": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra_relaxed",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
    },
    # ========== 视频放大 (Video Upsampler) ==========
    # 仅 3.1 支持，需要先生成视频后再放大，可能需要 30 分钟
    # T2V 4K 放大版
    "veo_3_1_t2v_fast_portrait_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    "veo_3_1_t2v_fast_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    "veo_3_1_t2v_fast_portrait_ultra_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    "veo_3_1_t2v_fast_ultra_4k": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    # T2V 1080P 放大版
    "veo_3_1_t2v_fast_portrait_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    "veo_3_1_t2v_fast_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    "veo_3_1_t2v_fast_portrait_ultra_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    "veo_3_1_t2v_fast_ultra_1080p": {
        "type": "video",
        "video_type": "t2v",
        "model_key": "veo_3_1_t2v_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    # I2V 4K 放大版
    "veo_3_1_i2v_s_fast_portrait_ultra_fl_4k": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    "veo_3_1_i2v_s_fast_ultra_fl_4k": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    # I2V 1080P 放大版
    "veo_3_1_i2v_s_fast_portrait_ultra_fl_1080p": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_portrait_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    "veo_3_1_i2v_s_fast_ultra_fl_1080p": {
        "type": "video",
        "video_type": "i2v",
        "model_key": "veo_3_1_i2v_s_fast_ultra_fl",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 1,
        "max_images": 2,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    # R2V 4K 放大版
    "veo_3_1_r2v_fast_portrait_ultra_4k": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    "veo_3_1_r2v_fast_ultra_4k": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_4K",
            "model_key": "veo_3_1_upsampler_4k",
        },
    },
    # R2V 1080P 放大版
    "veo_3_1_r2v_fast_portrait_ultra_1080p": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    "veo_3_1_r2v_fast_ultra_1080p": {
        "type": "video",
        "video_type": "r2v",
        "model_key": "veo_3_1_r2v_fast_landscape_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "upsample": {
            "resolution": "VIDEO_RESOLUTION_1080P",
            "model_key": "veo_3_1_upsampler_1080p",
        },
    },
    # ========== 视频续写 (Extend - Video Continuation) ==========
    # 基于已生成的视频续写7秒，最多续写20次（最长148秒）
    # 需要提供源视频的 mediaGenerationId
    # VEO 3.1 Extend (横竖屏)
    "veo_3_1_extend_portrait": {
        "type": "video",
        "video_type": "extend",
        "model_key": "veo_3_1_extend_fast_portrait_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": False,
        "requires_video_id": True,
    },
    "veo_3_1_extend": {
        "type": "video",
        "video_type": "extend",
        "model_key": "veo_3_1_extend_fast_ultra",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": False,
        "requires_video_id": True,
    },
    # ========== Gemini Omni Flash ==========
    # 2026-11-08 实测上游真实请求：
    # - 纯文本 -> YhhmEf, videoModelKey=macaron_cookie_t2v_8s
    # - 参考图 -> MZZa6b, videoModelKey=macaron_cookie_r2v_8s
    # - 上一代 Omni 1.1 (abra) 上游已标记 "Leaving Dec 5"，2026-12-05 下线
    "omni": {
        "type": "video",
        "video_type": "omni",
        "model_key": "macaron_cookie_t2v_8s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
        "reference_model_key": "macaron_cookie_r2v_8s",
        "reference_duration": 8,
        "reference_model_display_name": "Omni 1.2 Flash",
    },
    "omni_portrait": {
        "type": "video",
        "video_type": "omni",
        "model_key": "macaron_cookie_t2v_8s",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
        "supports_images": True,
        "min_images": 0,
        "max_images": 3,
        "use_v2_model_config": True,
        "allow_tier_upgrade": False,
        "reference_model_key": "macaron_cookie_r2v_8s",
        "reference_duration": 8,
        "reference_model_display_name": "Omni 1.2 Flash",
    },
}


def _make_t2v_config(
    model_key: str,
    aspect_ratio: str,
    *,
    use_v2_model_config: bool = False,
    allow_tier_upgrade: bool = True,
    upsample: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "type": "video",
        "video_type": "t2v",
        "model_key": model_key,
        "aspect_ratio": aspect_ratio,
        "supports_images": False,
    }
    if use_v2_model_config:
        cfg["use_v2_model_config"] = True
    if not allow_tier_upgrade:
        cfg["allow_tier_upgrade"] = False
    if upsample:
        cfg["upsample"] = upsample
    return cfg


def _make_i2v_config(
    model_key: str,
    aspect_ratio: str,
    *,
    min_images: int = 1,
    max_images: int = 2,
    use_v2_model_config: bool = False,
    allow_tier_upgrade: bool = True,
    upsample: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "type": "video",
        "video_type": "i2v",
        "model_key": model_key,
        "aspect_ratio": aspect_ratio,
        "supports_images": True,
        "min_images": min_images,
        "max_images": max_images,
    }
    if use_v2_model_config:
        cfg["use_v2_model_config"] = True
    if not allow_tier_upgrade:
        cfg["allow_tier_upgrade"] = False
    if upsample:
        cfg["upsample"] = upsample
    return cfg


def _apply_veo_3_1_model_updates():
    """Keep the public aliases aligned with the current Veo 3.1 model families."""
    landscape = "VIDEO_ASPECT_RATIO_LANDSCAPE"
    portrait = "VIDEO_ASPECT_RATIO_PORTRAIT"

    def add_alias(alias: str, target: str):
        MODEL_CONFIG[alias] = dict(MODEL_CONFIG[target])

    def add_default_duration_aliases(
        base_alias: str,
        landscape_target: str,
        portrait_target: str,
        *,
        fl_suffix: bool = False,
    ):
        if fl_suffix:
            add_alias(f"{base_alias}_8s_fl", landscape_target)
            add_alias(f"{base_alias}_portrait_8s_fl", portrait_target)
            add_alias(f"{base_alias}_landscape_8s_fl", landscape_target)
            return

        add_alias(f"{base_alias}_8s", landscape_target)
        add_alias(f"{base_alias}_portrait_8s", portrait_target)
        add_alias(f"{base_alias}_landscape_8s", landscape_target)

    def add_default_duration_upsample_aliases(
        base_alias: str,
        resolution_name: str,
        landscape_target: str,
        portrait_target: str,
    ):
        add_alias(f"{base_alias}_8s_{resolution_name}", landscape_target)
        add_alias(f"{base_alias}_portrait_8s_{resolution_name}", portrait_target)
        add_alias(f"{base_alias}_landscape_8s_{resolution_name}", landscape_target)

    # Non-fast/non-lite Veo 3.1 aliases must call Quality upstream keys.
    MODEL_CONFIG["veo_3_1_t2v_landscape"].update({"model_key": "veo_3_1_t2v"})
    MODEL_CONFIG["veo_3_1_t2v_portrait"].update({"model_key": "veo_3_1_t2v_portrait"})
    MODEL_CONFIG["veo_3_1_i2v_s_landscape"].update({"model_key": "veo_3_1_i2v_s_fl"})
    MODEL_CONFIG["veo_3_1_i2v_s_portrait"].update(
        {"model_key": "veo_3_1_i2v_s_portrait_fl"}
    )
    MODEL_CONFIG["veo_3_1_extend"].update({"model_key": "veo_3_1_extend_landscape"})
    MODEL_CONFIG["veo_3_1_extend_portrait"].update(
        {"model_key": "veo_3_1_extend_portrait"}
    )

    for seconds in (4, 6):
        suffix = f"{seconds}s"

        # T2V duration variants.
        MODEL_CONFIG[f"veo_3_1_t2v_fast_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_fast_{suffix}", landscape
        )
        MODEL_CONFIG[f"veo_3_1_t2v_fast_portrait_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_fast_{suffix}", portrait
        )
        MODEL_CONFIG[f"veo_3_1_t2v_lite_{suffix}_landscape"] = _make_t2v_config(
            f"veo_3_1_t2v_lite_{suffix}",
            landscape,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_t2v_lite_{suffix}_portrait"] = _make_t2v_config(
            f"veo_3_1_t2v_lite_{suffix}",
            portrait,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_t2v_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_quality_{suffix}", landscape
        )
        MODEL_CONFIG[f"veo_3_1_t2v_portrait_{suffix}"] = _make_t2v_config(
            f"veo_3_1_t2v_quality_{suffix}", portrait
        )

        # I2V duration variants. FL keys are used for 2 images; the single-image path strips "_fl".
        MODEL_CONFIG[f"veo_3_1_i2v_s_fast_{suffix}_fl"] = _make_i2v_config(
            f"veo_3_1_i2v_s_fast_{suffix}_fl", landscape
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_fast_portrait_{suffix}_fl"] = _make_i2v_config(
            f"veo_3_1_i2v_s_fast_{suffix}_fl", portrait
        )
        MODEL_CONFIG[f"veo_3_1_i2v_lite_{suffix}_landscape"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}",
            landscape,
            min_images=1,
            max_images=1,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_i2v_lite_{suffix}_portrait"] = _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}",
            portrait,
            min_images=1,
            max_images=1,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        MODEL_CONFIG[f"veo_3_1_interpolation_lite_{suffix}_landscape"] = (
            _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}_fl",
            landscape,
            min_images=2,
            max_images=2,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        )
        MODEL_CONFIG[f"veo_3_1_interpolation_lite_{suffix}_portrait"] = (
            _make_i2v_config(
            f"veo_3_1_i2v_s_lite_{suffix}_fl",
            portrait,
            min_images=2,
            max_images=2,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_{suffix}"] = _make_i2v_config(
            f"veo_3_1_i2v_s_quality_{suffix}_fl", landscape
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{suffix}"] = _make_i2v_config(
            f"veo_3_1_i2v_s_quality_{suffix}_fl", portrait
        )

        for resolution_name, resolution, upsampler_model_key in (
            ("4k", "VIDEO_RESOLUTION_4K", "veo_3_1_upsampler_4k"),
            ("1080p", "VIDEO_RESOLUTION_1080P", "veo_3_1_upsampler_1080p"),
        ):
            upsample = {"resolution": resolution, "model_key": upsampler_model_key}
            MODEL_CONFIG[f"veo_3_1_t2v_{suffix}_{resolution_name}"] = _make_t2v_config(
                f"veo_3_1_t2v_quality_{suffix}", landscape, upsample=upsample
            )
            MODEL_CONFIG[f"veo_3_1_t2v_portrait_{suffix}_{resolution_name}"] = (
                _make_t2v_config(
                f"veo_3_1_t2v_quality_{suffix}", portrait, upsample=upsample
            )
            )
            MODEL_CONFIG[f"veo_3_1_i2v_s_{suffix}_{resolution_name}"] = (
                _make_i2v_config(
                f"veo_3_1_i2v_s_quality_{suffix}_fl", landscape, upsample=upsample
            )
            )
            MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{suffix}_{resolution_name}"] = (
                _make_i2v_config(
                f"veo_3_1_i2v_s_quality_{suffix}_fl", portrait, upsample=upsample
            )
            )

    for resolution_name, resolution, upsampler_model_key in (
        ("4k", "VIDEO_RESOLUTION_4K", "veo_3_1_upsampler_4k"),
        ("1080p", "VIDEO_RESOLUTION_1080P", "veo_3_1_upsampler_1080p"),
    ):
        upsample = {"resolution": resolution, "model_key": upsampler_model_key}
        MODEL_CONFIG[f"veo_3_1_t2v_{resolution_name}"] = _make_t2v_config(
            "veo_3_1_t2v", landscape, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_t2v_portrait_{resolution_name}"] = _make_t2v_config(
            "veo_3_1_t2v_portrait", portrait, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_{resolution_name}"] = _make_i2v_config(
            "veo_3_1_i2v_s_fl", landscape, upsample=upsample
        )
        MODEL_CONFIG[f"veo_3_1_i2v_s_portrait_{resolution_name}"] = _make_i2v_config(
            "veo_3_1_i2v_s_portrait_fl", portrait, upsample=upsample
        )

    for seconds in (4, 6):
        suffix = f"{seconds}s"

        # Explicit landscape names for /v1/models; short landscape names remain compatible.
        add_alias(f"veo_3_1_t2v_fast_landscape_{suffix}", f"veo_3_1_t2v_fast_{suffix}")
        add_alias(f"veo_3_1_t2v_landscape_{suffix}", f"veo_3_1_t2v_{suffix}")
        add_alias(
            f"veo_3_1_i2v_s_fast_landscape_{suffix}_fl",
            f"veo_3_1_i2v_s_fast_{suffix}_fl",
        )
        add_alias(f"veo_3_1_i2v_s_landscape_{suffix}", f"veo_3_1_i2v_s_{suffix}")

        add_alias(
            f"veo_3_1_t2v_lite_landscape_{suffix}",
            f"veo_3_1_t2v_lite_{suffix}_landscape",
        )
        add_alias(
            f"veo_3_1_t2v_lite_portrait_{suffix}", f"veo_3_1_t2v_lite_{suffix}_portrait"
        )
        add_alias(
            f"veo_3_1_i2v_lite_landscape_{suffix}",
            f"veo_3_1_i2v_lite_{suffix}_landscape",
        )
        add_alias(
            f"veo_3_1_i2v_lite_portrait_{suffix}", f"veo_3_1_i2v_lite_{suffix}_portrait"
        )
        add_alias(
            f"veo_3_1_interpolation_lite_landscape_{suffix}",
            f"veo_3_1_interpolation_lite_{suffix}_landscape",
        )
        add_alias(
            f"veo_3_1_interpolation_lite_portrait_{suffix}",
            f"veo_3_1_interpolation_lite_{suffix}_portrait",
        )

        for resolution_name in ("4k", "1080p"):
            add_alias(
                f"veo_3_1_t2v_landscape_{suffix}_{resolution_name}",
                f"veo_3_1_t2v_{suffix}_{resolution_name}",
            )
            add_alias(
                f"veo_3_1_i2v_s_landscape_{suffix}_{resolution_name}",
                f"veo_3_1_i2v_s_{suffix}_{resolution_name}",
            )

    for resolution_name in ("4k", "1080p"):
        add_alias(
            f"veo_3_1_t2v_landscape_{resolution_name}", f"veo_3_1_t2v_{resolution_name}"
        )
        add_alias(
            f"veo_3_1_i2v_s_landscape_{resolution_name}",
            f"veo_3_1_i2v_s_{resolution_name}",
        )

    add_alias("veo_3_1_r2v_fast_landscape", "veo_3_1_r2v_fast")
    add_alias("veo_3_1_r2v_fast_landscape_ultra", "veo_3_1_r2v_fast_ultra")
    add_alias(
        "veo_3_1_r2v_fast_landscape_ultra_relaxed", "veo_3_1_r2v_fast_ultra_relaxed"
    )
    add_alias("veo_3_1_r2v_fast_landscape_ultra_4k", "veo_3_1_r2v_fast_ultra_4k")
    add_alias("veo_3_1_r2v_fast_landscape_ultra_1080p", "veo_3_1_r2v_fast_ultra_1080p")

    add_default_duration_aliases(
        "veo_3_1_t2v_fast",
        "veo_3_1_t2v_fast_landscape",
        "veo_3_1_t2v_fast_portrait",
    )
    add_default_duration_aliases(
        "veo_3_1_t2v",
        "veo_3_1_t2v_landscape",
        "veo_3_1_t2v_portrait",
    )
    add_default_duration_aliases(
        "veo_3_1_i2v_s_fast",
        "veo_3_1_i2v_s_fast_fl",
        "veo_3_1_i2v_s_fast_portrait_fl",
        fl_suffix=True,
    )
    add_default_duration_aliases(
        "veo_3_1_i2v_s",
        "veo_3_1_i2v_s_landscape",
        "veo_3_1_i2v_s_portrait",
    )
    add_default_duration_aliases(
        "veo_3_1_r2v_fast",
        "veo_3_1_r2v_fast",
        "veo_3_1_r2v_fast_portrait",
    )
    add_alias("veo_3_1_r2v_fast_ultra_8s", "veo_3_1_r2v_fast_ultra")
    add_alias("veo_3_1_r2v_fast_portrait_ultra_8s", "veo_3_1_r2v_fast_portrait_ultra")
    add_alias("veo_3_1_r2v_fast_landscape_ultra_8s", "veo_3_1_r2v_fast_ultra")
    add_alias(
        "veo_3_1_r2v_fast_ultra_relaxed_8s",
        "veo_3_1_r2v_fast_ultra_relaxed",
    )
    add_alias(
        "veo_3_1_r2v_fast_portrait_ultra_relaxed_8s",
        "veo_3_1_r2v_fast_portrait_ultra_relaxed",
    )
    add_alias(
        "veo_3_1_r2v_fast_landscape_ultra_relaxed_8s",
        "veo_3_1_r2v_fast_ultra_relaxed",
    )

    add_alias("veo_3_1_t2v_lite_8s_landscape", "veo_3_1_t2v_lite_landscape")
    add_alias("veo_3_1_t2v_lite_8s_portrait", "veo_3_1_t2v_lite_portrait")
    add_alias("veo_3_1_t2v_lite_landscape_8s", "veo_3_1_t2v_lite_landscape")
    add_alias("veo_3_1_t2v_lite_portrait_8s", "veo_3_1_t2v_lite_portrait")
    add_alias("veo_3_1_i2v_lite_8s_landscape", "veo_3_1_i2v_lite_landscape")
    add_alias("veo_3_1_i2v_lite_8s_portrait", "veo_3_1_i2v_lite_portrait")
    add_alias("veo_3_1_i2v_lite_landscape_8s", "veo_3_1_i2v_lite_landscape")
    add_alias("veo_3_1_i2v_lite_portrait_8s", "veo_3_1_i2v_lite_portrait")
    add_alias(
        "veo_3_1_interpolation_lite_8s_landscape",
        "veo_3_1_interpolation_lite_landscape",
    )
    add_alias(
        "veo_3_1_interpolation_lite_8s_portrait",
        "veo_3_1_interpolation_lite_portrait",
    )
    add_alias(
        "veo_3_1_interpolation_lite_landscape_8s",
        "veo_3_1_interpolation_lite_landscape",
    )
    add_alias(
        "veo_3_1_interpolation_lite_portrait_8s",
        "veo_3_1_interpolation_lite_portrait",
    )

    for resolution_name in ("4k", "1080p"):
        add_default_duration_upsample_aliases(
            "veo_3_1_t2v",
            resolution_name,
            f"veo_3_1_t2v_{resolution_name}",
            f"veo_3_1_t2v_portrait_{resolution_name}",
        )
        add_default_duration_upsample_aliases(
            "veo_3_1_i2v_s",
            resolution_name,
            f"veo_3_1_i2v_s_{resolution_name}",
            f"veo_3_1_i2v_s_portrait_{resolution_name}",
        )


_apply_veo_3_1_model_updates()


def _apply_current_flow_model_catalog():
    """Expose the current Flow model families while retaining hidden legacy aliases."""
    landscape = "VIDEO_ASPECT_RATIO_LANDSCAPE"
    portrait = "VIDEO_ASPECT_RATIO_PORTRAIT"

    for config_entry in MODEL_CONFIG.values():
        config_entry["listed"] = False

    def register(
        model_id: str,
        config_entry: Dict[str, Any],
        display_name: str,
        *,
        listed: bool = False,
    ):
        config_entry = dict(config_entry)
        config_entry["listed"] = listed
        config_entry["display_name"] = display_name
        MODEL_CONFIG[model_id] = config_entry

    IMAGE_ASPECT_CONFIGS = (
        ("landscape", "IMAGE_ASPECT_RATIO_LANDSCAPE"),
        ("portrait", "IMAGE_ASPECT_RATIO_PORTRAIT"),
        ("square", "IMAGE_ASPECT_RATIO_SQUARE"),
        ("four-three", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE"),
        ("three-four", "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR"),
        ("two-three", "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE"),
        ("three-two", "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO"),
        ("four-five", "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE"),
        ("five-four", "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR"),
        ("ultrawide", "IMAGE_ASPECT_RATIO_ULTRAWIDE"),
        ("one-four", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR"),
        ("four-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE"),
        ("one-eight", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT"),
        ("eight-one", "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE"),
    )
    IMAGE_SIZE_CONFIGS = (
        ("", None),
        ("-2k", "UPSAMPLE_IMAGE_RESOLUTION_2K"),
        ("-4k", "UPSAMPLE_IMAGE_RESOLUTION_4K"),
        ("-8k", "UPSAMPLE_IMAGE_RESOLUTION_E"),
    )

    def _register_image_family(
        prefix: str,
        upstream_model: str,
        display_name: str,
        *,
        is_listed: bool,
        thinking_level: Optional[str] = None,
        native_2k: bool = False,
    ) -> None:
        for aspect_suffix, aspect_enum in IMAGE_ASPECT_CONFIGS:
            for size_suffix, upsample_enum in IMAGE_SIZE_CONFIGS:
                entry: Dict[str, Any] = {
                    "type": "image",
                    "model_name": upstream_model,
                    "aspect_ratio": aspect_enum,
                    "listed": is_listed,
                    "display_name": display_name,
                }
                if upsample_enum:
                    entry["upsample"] = upsample_enum
                if thinking_level is not None:
                    entry["thinking_level"] = thinking_level
                if native_2k:
                    entry["native_2k"] = True
                MODEL_CONFIG[f"{prefix}-{aspect_suffix}{size_suffix}"] = entry

    _register_image_family(
        "gemini-3.0-pro-image",
        "GEM_PIX_2",
        "Nano Banana Pro",
        is_listed=False,
    )
    _register_image_family(
        "gemini-3.1-flash-image",
        "BELUGA",
        "Nano Banana 2.1",
        is_listed=False,
    )
    _register_image_family(
        "gemini-3.1-flash-lite-image",
        "HARBOR_SEAL",
        "Nano Banana 2 Lite",
        is_listed=False,
    )
    _register_image_family(
        "gemini-3.1-flash-image-thinking-low",
        "BELUGA_THINKING_MED",
        "Nano Banana 3 Thinking (Low)",
        is_listed=False,
        thinking_level="low",
        native_2k=True,
    )
    _register_image_family(
        "gemini-3.1-flash-image-thinking-medium",
        "BELUGA_THINKING_MED",
        "Nano Banana 3 Thinking (Medium)",
        is_listed=False,
        thinking_level="medium",
        native_2k=True,
    )
    _register_image_family(
        "gemini-3.1-flash-image-thinking-high",
        "BELUGA_THINKING_MED",
        "Nano Banana 3 Thinking (High)",
        is_listed=False,
        thinking_level="high",
        native_2k=True,
    )

    register(
        "nano-banana-3",
        {
            "type": "image",
            "model_name": "BELUGA_THINKING_MED",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
            "thinking_level": "medium",
            "native_2k": True,
        },
        "Nano Banana 3",
        listed=True,
    )
    register(
        "gemini-3.1-flash-image",
        {
            "type": "image",
            "model_name": "BELUGA",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        },
        "Nano Banana 2.1",
        listed=True,
    )
    register(
        "gemini-3.1-flash-lite-image",
        {
            "type": "image",
            "model_name": "HARBOR_SEAL",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        },
        "Nano Banana 2 Lite",
        listed=True,
    )
    register(
        "gemini-3.0-pro-image",
        {
            "type": "image",
            "model_name": "GEM_PIX_2",
            "aspect_ratio": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        },
        "Nano Banana Pro",
        listed=True,
    )
    register(
        "gemini-flow-svg",
        {"type": "svg", "model_name": "FLOW_SVG"},
        "Flow Layered SVG",
        listed=True,
    )
    register(
        "gemini-flow-layers",
        {"type": "layers", "model_name": "FLOW_LAYERS"},
        "Flow Image to Layers",
        listed=True,
    )
    register(
        "gemini-flow-segments",
        {"type": "segments", "model_name": "FLOW_SEGMENTS"},
        "Flow Object Segmentation",
        listed=True,
    )

    def t2v(model_key: str, aspect_ratio: str) -> Dict[str, Any]:
        return _make_t2v_config(
            model_key,
            aspect_ratio,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )

    def i2v(model_key: str, aspect_ratio: str, max_images: int = 2) -> Dict[str, Any]:
        return _make_i2v_config(
            model_key,
            aspect_ratio,
            min_images=1,
            max_images=max_images,
            use_v2_model_config=True,
            allow_tier_upgrade=False,
        )

    def r2v(model_key: str, aspect_ratio: str) -> Dict[str, Any]:
        return {
            "type": "video",
            "video_type": "r2v",
            "model_key": model_key,
            "aspect_ratio": aspect_ratio,
            "supports_images": True,
            "min_images": 1,
            "max_images": 3,
            "use_v2_model_config": True,
            "allow_tier_upgrade": False,
        }

    def extend(model_key: str, aspect_ratio: str) -> Dict[str, Any]:
        return {
            "type": "video",
            "video_type": "extend",
            "model_key": model_key,
            "aspect_ratio": aspect_ratio,
            "supports_images": False,
            "use_v2_model_config": True,
            "allow_tier_upgrade": False,
        }

    # Veo 3.1 Lite. 实测 2026-09：Pro 账号对 lite 全系（含 *_low_priority 变体）
    # 均返回 MODEL_ACCESS_DENIED，veo 系需更高级别订阅；key 保持上游默认值。
    for seconds, key in (
        (4, "veo_3_1_t2v_lite_4s"),
        (6, "veo_3_1_t2v_lite_6s"),
        (8, "veo_3_1_t2v_lite"),
    ):
        for orientation, ratio in (("landscape", landscape), ("portrait", portrait)):
            register(
                f"veo-3.1-lite-{seconds}s-{orientation}",
                t2v(key, ratio),
                f"Veo 3.1 - Lite · {seconds}s · {orientation}",
            )

    # Veo 3.1 Fast. Current 4s/6s consumer access uses relaxed usage keys.
    for seconds, landscape_key, portrait_key in (
        (4, "veo_3_1_t2v_fast_4s_relaxed", "veo_3_1_t2v_fast_4s_relaxed"),
        (6, "veo_3_1_t2v_fast_6s_relaxed", "veo_3_1_t2v_fast_6s_relaxed"),
        (8, "veo_3_1_t2v_fast", "veo_3_1_t2v_fast_portrait"),
    ):
        register(
            f"veo-3.1-fast-{seconds}s-landscape",
            t2v(landscape_key, landscape),
            f"Veo 3.1 - Fast · {seconds}s · landscape",
        )
        register(
            f"veo-3.1-fast-{seconds}s-portrait",
            t2v(portrait_key, portrait),
            f"Veo 3.1 - Fast · {seconds}s · portrait",
        )

    # Veo 3.1 Quality.
    for seconds, landscape_key, portrait_key in (
        (4, "veo_3_1_t2v_quality_4s", "veo_3_1_t2v_quality_4s"),
        (6, "veo_3_1_t2v_quality_6s", "veo_3_1_t2v_quality_6s"),
        (8, "veo_3_1_t2v", "veo_3_1_t2v_portrait"),
    ):
        register(
            f"veo-3.1-quality-{seconds}s-landscape",
            t2v(landscape_key, landscape),
            f"Veo 3.1 - Quality · {seconds}s · landscape",
        )
        register(
            f"veo-3.1-quality-{seconds}s-portrait",
            t2v(portrait_key, portrait),
            f"Veo 3.1 - Quality · {seconds}s · portrait",
        )

    # Omni 1.1 Flash (upstream family key: abra). This is verified by a live
    # generation using abra_t2v_4s. Upstream marks this family "Leaving Dec 5"
    # (removed on 2026-12-05); kept until then for existing callers.
    for seconds in (4, 6, 8, 10):
        for orientation, ratio in (("landscape", landscape), ("portrait", portrait)):
            register(
                f"omni-1.1-flash-{seconds}s-{orientation}",
                {
                    "type": "video",
                    "video_type": "omni",
                    "model_key": f"abra_t2v_{seconds}s",
                    "reference_model_key": f"abra_r2v_{seconds}s",
                    "reference_duration": seconds,
                    "aspect_ratio": ratio,
                    "supports_images": True,
                    "min_images": 0,
                    "max_images": 3,
                    "use_v2_model_config": True,
                    "allow_tier_upgrade": False,
                },
                f"Omni 1.1 Flash · {seconds}s · {orientation}",
            )

    # Omni 1.2 Flash (upstream family key: macaron_cookie). Verified by a live
    # generation captured on 2026-11-08: YhhmEf with videoModelKey
    # macaron_cookie_t2v_8s. Both orientations support 3s-15s; 11s-15s require
    # a Google AI Plus, Pro, or Ultra subscription. Flow defaults to 720p; GetModels
    # (2026-12-15) lists a *_360p key for every variant, exposed as "-360p" models.
    for model_suffix, key_suffix, label in (("", "", ""), ("-360p", "_360p", " · 360p")):
        for seconds in range(3, 16):
            for orientation, ratio in (("landscape", landscape), ("portrait", portrait)):
                register(
                    f"omni-1.2-flash-{seconds}s-{orientation}{model_suffix}",
                    {
                        "type": "video",
                        "video_type": "omni",
                        "model_key": f"macaron_cookie_t2v_{seconds}s{key_suffix}",
                        "reference_model_key": f"macaron_cookie_r2v_{seconds}s{key_suffix}",
                        "reference_duration": seconds,
                        "aspect_ratio": ratio,
                        "supports_images": True,
                        "min_images": 0,
                        "max_images": 3,
                        "use_v2_model_config": True,
                        "allow_tier_upgrade": False,
                    },
                    f"Omni 1.2 Flash · {seconds}s · {orientation}{label}",
                )
    # Current image-to-video and reference-video variants.
    for seconds, lite_key, fast_key, quality_key in (
        (
            4,
            "veo_3_1_i2v_s_lite_4s_fl",
            "veo_3_1_i2v_s_fast_4s_fl_relaxed",
            "veo_3_1_i2v_s_quality_4s_fl",
        ),
        (
            6,
            "veo_3_1_i2v_s_lite_6s_fl",
            "veo_3_1_i2v_s_fast_6s_fl_relaxed",
            "veo_3_1_i2v_s_quality_6s_fl",
        ),
    ):
        for family, key in (
            ("lite", lite_key),
            ("fast", fast_key),
            ("quality", quality_key),
        ):
            for orientation, ratio in (
                ("landscape", landscape),
                ("portrait", portrait),
            ):
                register(
                    f"veo-3.1-{family}-i2v-{seconds}s-{orientation}",
                    i2v(key, ratio),
                    f"Veo 3.1 - {family.title()} I2V · {seconds}s · {orientation}",
                )

    for orientation, ratio, fast_key in (
        ("landscape", landscape, "veo_3_1_r2v_fast_landscape"),
        ("portrait", portrait, "veo_3_1_r2v_fast_portrait"),
    ):
        register(
            f"veo-3.1-fast-r2v-8s-{orientation}",
            r2v(fast_key, ratio),
            f"Veo 3.1 - Fast R2V · 8s · {orientation}",
        )
        register(
            f"veo-3.1-lite-r2v-8s-{orientation}",
            r2v("veo_3_1_r2v_lite", ratio),
            f"Veo 3.1 - Lite R2V · 8s · {orientation}",
        )

    for orientation, ratio, fast_key, quality_key in (
        (
            "landscape",
            landscape,
            "veo_3_1_extend_fast_landscape_ultra_relaxed",
            "veo_3_1_extend_landscape",
        ),
        (
            "portrait",
            portrait,
            "veo_3_1_extend_fast_portrait_ultra_relaxed",
            "veo_3_1_extend_portrait",
        ),
    ):
        register(
            f"veo-3.1-fast-extend-8s-{orientation}",
            extend(fast_key, ratio),
            f"Veo 3.1 - Fast Extend · {orientation}",
        )
        register(
            f"veo-3.1-quality-extend-8s-{orientation}",
            extend(quality_key, ratio),
            f"Veo 3.1 - Quality Extend · {orientation}",
        )
        register(
            f"veo-3.1-lite-extend-8s-{orientation}",
            extend("veo_3_1_extension_lite", ratio),
            f"Veo 3.1 - Lite Extend · {orientation}",
        )
        # Omni 1.2 Flash native extend (fZytfe, macaron_cookie_extend_{3..10}s) returns the cumulative clip
        # with audio, vocal timbre and beat continued in one take.
        for seconds in range(3, 11):
            for model_suffix, key_suffix, label in (
                ("", "", ""),
                ("-360p", "_360p", " · 360p"),
            ):
                register(
                    f"omni-1.2-flash-extend-{seconds}s-{orientation}{model_suffix}",
                    extend(f"macaron_cookie_extend_{seconds}s{key_suffix}", ratio),
                    f"Omni 1.2 Flash Extend · {seconds}s · {orientation}{label}",
                )

    register(
        "omni-1.2-flash",
        {
            "type": "video",
            "video_type": "omni",
            "model_key": "macaron_cookie_t2v_8s",
            "reference_model_key": "macaron_cookie_r2v_8s",
            "reference_duration": 8,
            "aspect_ratio": landscape,
            "supports_images": True,
            "min_images": 0,
            "max_images": 3,
            "use_v2_model_config": True,
            "allow_tier_upgrade": False,
        },
        "Omni 1.2 Flash",
        listed=True,
    )
    register(
        "omni-1.2-flash-extend",
        extend("macaron_cookie_extend_8s", landscape),
        "Omni 1.2 Flash Extend",
        listed=True,
    )
    register(
        "veo-3.1-fast",
        t2v("veo_3_1_t2v_fast", landscape),
        "Veo 3.1 Fast",
        listed=True,
    )
    register(
        "veo-3.1-quality",
        t2v("veo_3_1_t2v", landscape),
        "Veo 3.1 Quality",
        listed=True,
    )
    register(
        "veo-3.1-lite",
        t2v("veo_3_1_t2v_lite", landscape),
        "Veo 3.1 Lite",
        listed=True,
    )
    register(
        "veo-3.1-fast-extend",
        extend("veo_3_1_extend_fast_landscape_ultra_relaxed", landscape),
        "Veo 3.1 Fast Extend",
        listed=True,
    )
    register(
        "veo-3.1-quality-extend",
        extend("veo_3_1_extend_landscape", landscape),
        "Veo 3.1 Quality Extend",
        listed=True,
    )
    register(
        "veo-3.1-lite-extend",
        extend("veo_3_1_extension_lite", landscape),
        "Veo 3.1 Lite Extend",
        listed=True,
    )
    register(
        "omni-1.1-flash",
        {
            "type": "video",
            "video_type": "omni",
            "model_key": "abra_t2v_8s",
            "reference_model_key": "abra_r2v_8s",
            "reference_duration": 8,
            "aspect_ratio": landscape,
            "supports_images": True,
            "min_images": 0,
            "max_images": 3,
            "use_v2_model_config": True,
            "allow_tier_upgrade": False,
        },
        "Omni 1.1 Flash · 8s · landscape",
    )


_apply_current_flow_model_catalog()


def _is_active_flow_video_model_key(model_key: str) -> bool:
    """Return True if an upstream Flow video model key is still active in Flow's catalog.

    Verified against live Flow HTrJv MODEL_CONFIG (Dec 2026):
    - Omni 1.2 Flash (`macaron_cookie_*`) replaced Omni 1.1 (`abra_*`), Veo 3.1 Fast, and Veo 3.1 Quality.
    - Veo 3.1 Lite remains active for T2V/I2V/R2V/interpolation, without extend (`veo_3_1_extension_lite` is retired).
    """
    key = str(model_key or "").strip().lower()
    if not key:
        return False
    if key.startswith("macaron_cookie"):
        return True
    if (
        key.startswith("veo_3_1_")
        and "lite" in key
        and "extension" not in key
        and "extend" not in key
    ):
        return True
    return False


def _mark_deprecated_flow_models() -> None:
    """Mark retired Flow video models so /v1/models hides them and requests fail fast before token use."""
    for cfg in MODEL_CONFIG.values():
        if cfg.get("type") != "video":
            continue
        model_key = str(cfg.get("model_key") or "")
        reference_model_key = str(cfg.get("reference_model_key") or "")
        if _is_active_flow_video_model_key(model_key) and (
            not reference_model_key
            or _is_active_flow_video_model_key(reference_model_key)
        ):
            continue
        cfg["listed"] = False
        cfg["deprecated"] = True
        cfg["replacement"] = (
            "omni-1.2-flash-extend"
            if cfg.get("video_type") == "extend"
            else "omni-1.2-flash"
        )


_mark_deprecated_flow_models()


_KNOWN_VIDEO_MODEL_KEYS_CACHE: tuple[int, frozenset[str]] = (0, frozenset())


def _known_video_model_keys() -> frozenset[str]:
    global _KNOWN_VIDEO_MODEL_KEYS_CACHE
    cached_len, cached_keys = _KNOWN_VIDEO_MODEL_KEYS_CACHE
    current_len = len(MODEL_CONFIG)
    if cached_len == current_len and cached_keys:
        return cached_keys
    keys = frozenset(
        cfg["model_key"]
        for cfg in MODEL_CONFIG.values()
        if cfg.get("type") == "video" and cfg.get("model_key")
    )
    _KNOWN_VIDEO_MODEL_KEYS_CACHE = (current_len, keys)
    return keys


def _resolve_tier_two_model_key(model_key: str) -> str:
    """Only upgrade to an ultra key when that exact upstream key is known valid."""
    if "ultra" in model_key:
        return model_key
    if "_fl" in model_key:
        candidate = model_key.replace("_fl", "_ultra_fl")
    else:
        candidate = model_key + "_ultra"
    return candidate if candidate in _known_video_model_keys() else model_key


def source_video_validation_error(model_config: dict, count: int) -> Optional[str]:
    if not count:
        return None
    if model_config.get("video_type") != "omni":
        return "仅 Omni 模型支持源视频。"
    if model_config["model_key"].endswith("_360p"):
        return "Omni 视频编辑不支持 360p 输出。"
    if count > 1:
        return f"Omni 视频编辑仅支持 1 个源视频，当前提供了 {count} 个。"
    return None


class GenerationHandler:
    """统一生成处理器"""

    def __init__(
        self,
        flow_client,
        token_manager,
        load_balancer,
        db,
        concurrency_manager,
        proxy_manager,
    ):
        cache_dir = Path(__file__).resolve().parents[2] / "tmp"
        self.flow_client = flow_client
        self.token_manager = token_manager
        self.load_balancer = load_balancer
        self.db = db
        self.concurrency_manager = concurrency_manager
        self.proxy_manager = proxy_manager
        self.file_cache = FileCache(
            cache_dir=str(cache_dir),
            default_timeout=config.cache_timeout,
            proxy_manager=proxy_manager,
            flow_client=flow_client,
        )

    @staticmethod
    def _extract_video_media_id_from_url(video_url: Optional[str]) -> str:
        match = re.search(r"/video/([0-9a-fA-F-]{36})", video_url or "")
        return match.group(1) if match else ""

    @staticmethod
    def _cache_video_media_origin(
        media_id: str, token_id: Optional[int], project_id: str
    ) -> None:
        normalized_media_id = str(media_id or "").strip()
        normalized_project_id = str(project_id or "").strip()
        if not normalized_media_id or not normalized_project_id:
            return
        _VIDEO_MEDIA_ORIGINS.pop(normalized_media_id, None)
        while len(_VIDEO_MEDIA_ORIGINS) >= _VIDEO_MEDIA_ORIGINS_MAX:
            oldest_key = next(iter(_VIDEO_MEDIA_ORIGINS))
            _VIDEO_MEDIA_ORIGINS.pop(oldest_key, None)
        _VIDEO_MEDIA_ORIGINS[normalized_media_id] = (token_id, normalized_project_id)

    async def _get_video_media_origin(
        self, media_id: Optional[str]
    ) -> Optional[Tuple[Optional[int], str]]:
        normalized_media_id = str(media_id or "").strip()
        if not normalized_media_id:
            return None

        cached = _VIDEO_MEDIA_ORIGINS.get(normalized_media_id)
        if cached is not None:
            return cached

        db = getattr(self, "db", None)
        getter = getattr(db, "get_video_media_origin", None)
        if not callable(getter):
            return None

        try:
            origin = await getter(normalized_media_id)
        except Exception as exc:
            debug_logger.log_warning(
                f"[VIDEO_ORIGIN] Failed to load origin for {normalized_media_id}: {exc}"
            )
            return None

        if origin is not None:
            self._cache_video_media_origin(normalized_media_id, origin[0], origin[1])
        return origin

    async def _record_video_media_origin(
        self,
        media_id: Optional[str],
        token_id: Optional[int],
        project_id: Optional[str],
    ) -> None:
        normalized_media_id = str(media_id or "").strip()
        normalized_project_id = str(project_id or "").strip()
        if not normalized_media_id or not normalized_project_id:
            return

        self._cache_video_media_origin(
            normalized_media_id, token_id, normalized_project_id
        )

        db = getattr(self, "db", None)
        upserter = getattr(db, "upsert_video_media_origin", None)
        if not callable(upserter):
            return

        try:
            await upserter(
                normalized_media_id,
                token_id,
                normalized_project_id,
                max_entries=_VIDEO_MEDIA_ORIGINS_MAX,
            )
        except Exception as exc:
            debug_logger.log_warning(
                f"[VIDEO_ORIGIN] Failed to persist origin for {normalized_media_id}: {exc}"
            )

    def _create_generation_result(self) -> Dict[str, Any]:
        """????????????????"""
        return dict(success=False, error_message=None, error_emitted=False)

    def _create_response_state(self) -> Dict[str, Any]:
        """为单次请求创建独立的响应状态，避免并发请求互相污染。"""
        return {
            "url": None,
            "generated_assets": None,
            "base_url": None,
        }

    def _mark_generation_failed(
        self,
        generation_result: Optional[Dict[str, Any]],
        error_message: str,
        *,
        status_code: int = 500,
        error_code: Optional[str] = None,
        cause: Optional[Exception] = None,
    ):
        """保存响应状态；轮询异常转成用户提示前，按原始异常判断错误归属。"""
        if generation_result is not None:
            generation_result.update(
                success=False,
                error_message=error_message,
                error_emitted=True,
                status_code=status_code,
                error_code=error_code,
                count_token_error=status_code != 400
                and error_code != "content_policy_violation"
                and self._should_count_token_error(
                    cause if cause is not None else error_message
                ),
            )

    def _generation_error_response(
        self,
        generation_result: Optional[Dict[str, Any]],
        message: str,
        status_code: int,
        *,
        error_code: Optional[str] = None,
        cause: Optional[Exception] = None,
    ) -> str:
        self._mark_generation_failed(
            generation_result,
            message,
            status_code=status_code,
            error_code=error_code,
            cause=cause,
        )
        return self._create_error_response(
            message, status_code=status_code, error_code=error_code
        )

    def _mark_generation_succeeded(self, generation_result: Optional[Dict[str, Any]]):
        """???????"""
        if isinstance(generation_result, dict):
            generation_result["success"] = True
            generation_result["error_message"] = None
            generation_result["error_emitted"] = False

    async def _resolve_video_asset(
        self,
        token,
        operation: Dict[str, Any],
    ) -> Dict[str, Any]:
        """按当前上游逻辑解析视频资产：状态由 media 决定，URL 通过 redirect 二段获取。"""
        metadata = (operation.get("operation") or {}).get("metadata", {}) or {}
        video_info = (
            metadata.get("video", {}) if isinstance(metadata.get("video"), dict) else {}
        )
        project_id = (
            str(operation.get("projectId") or video_info.get("projectId") or "").strip()
            or None
        )
        media_name = (
            operation.get("mediaName")
            or video_info.get("mediaName")
        )
        # as29s indexes by generation operation id, not mediaName; the two are
        # distinct UUIDs and the wrong one comes back as code=[5] (NOT_FOUND).
        media_generation_id = (
            video_info.get("mediaGenerationId")
            or operation.get("name")
            or (operation.get("operation") or {}).get("name")
        )
        media_lookup_id = media_generation_id or media_name

        # jwpduf 轮询响应可能已携带带签名的 flow-content 直链（与图片路径一致），
        # 直接复用；仅在没有直链时才通过 as29s 换取（部分模型如 abra 的
        # media 名不被 as29s 接受，会返回 code=[5]）。
        video_url = str(video_info.get("fifeUrl") or "").strip()
        if not video_url and media_lookup_id:
            video_url = (
                await self.flow_client.get_media_url_redirect(
                    getattr(token, "st", ""),
                    media_lookup_id,
                    media_url_type="MEDIA_URL_TYPE_FULL_MEDIA",
                    google_cookies=getattr(token, "google_cookies", None),
                    token_id=getattr(token, "id", None),
                    project_id=project_id,
                )
                or ""
            )

        video_media_id = (
            self._extract_video_media_id_from_url(video_url)
            or str(media_generation_id or media_lookup_id or "")
        )

        return {
            "media_name": media_name or media_generation_id,
            "video_url": video_url,
            "video_media_id": video_media_id,
            "aspect_ratio": video_info.get("aspectRatio", "VIDEO_ASPECT_RATIO_LANDSCAPE"),
            "model": video_info.get("model"),
            "duration": video_info.get("duration"),
            "metadata": metadata,
            "video_info": video_info,
        }

    def _normalize_error_message(self, error_message: Any, max_length: int = 1000) -> str:
        """归一化错误文本，避免写入超长内容。"""
        text = str(error_message or "").strip() or "未知错误"
        if len(text) <= max_length:
            return text
        return f"{text[:max_length - 3]}..."

    def _resolve_video_model_key_for_tier(self, model_config: Dict[str, Any], user_tier: str) -> tuple[str, Optional[str]]:
        """根据账号层级调整视频模型 key。"""
        model_key = model_config["model_key"]
        allow_tier_upgrade = bool(model_config.get("allow_tier_upgrade", True))

        if user_tier == "PAYGATE_TIER_TWO":
            if allow_tier_upgrade and "ultra" not in model_key:
                upgraded_model_key = _resolve_tier_two_model_key(model_key)
                if upgraded_model_key != model_key:
                    return (
                        upgraded_model_key,
                        f"TIER_TWO 账号自动切换到 ultra 模型: {upgraded_model_key}",
                    )
            return model_key, None

        if user_tier == "PAYGATE_TIER_ONE" and "ultra" in model_key:
            model_key = model_key.replace("_ultra_fl", "_fl").replace("_ultra", "")
            return model_key, f"TIER_ONE 账号自动切换到标准模型: {model_key}"

        return model_key, None

    async def _fail_video_task(
        self, operations: Optional[List[Dict[str, Any]]], error_message: str
    ):
        """将视频任务收口到失败态，避免残留 processing。"""
        if not operations:
            return

        operation = operations[0] if operations else {}
        task_id = (operation.get("operation") or {}).get("name")
        if not task_id:
            return

        try:
            await self.db.update_task(
                task_id,
                status="failed",
                error_message=self._normalize_error_message(error_message),
                completed_at=time.time(),
            )
        except Exception as exc:
            debug_logger.log_error(f"[VIDEO] 更新任务失败状态失败: {exc}")

    async def check_token_availability(self, is_image: bool, is_video: bool) -> bool:
        """检查Token可用性

        Args:
            is_image: 是否检查图片生成Token
            is_video: 是否检查视频生成Token

        Returns:
            True表示有可用Token, False表示无可用Token
        """
        token_obj = await self.load_balancer.select_token(
            for_image_generation=is_image, for_video_generation=is_video
        )
        return token_obj is not None

    async def handle_generation(
        self,
        model: str,
        prompt: str,
        images: Optional[List[bytes]] = None,
        stream: bool = False,
        base_url_override: Optional[str] = None,
        video_media_id: Optional[str] = None,
        thinking_level: Optional[str] = None,
        segment_edits: Optional[List[Any]] = None,
        aspect_ratio_override: Optional[str] = None,
        image_count: Optional[int] = None,
        project_id_override: Optional[str] = None,
        project_name_override: Optional[str] = None,
        source_videos: Optional[List[bytes]] = None,
    ) -> AsyncGenerator:
        """统一生成入口

        Args:
            model: 模型名称
            prompt: 提示词
            images: 图片列表 (bytes格式)
            stream: 是否流式输出
            source_videos: Omni 视频编辑的源视频 (bytes, 最多 1 个)
        """
        start_time = time.time()
        token = None
        generation_type = None
        pending_token_state = {"active": False}
        request_id = f"gen-{int(start_time * 1000)}-{id(asyncio.current_task())}"
        perf_trace: Dict[str, Any] = {
            "request_id": request_id,
            "model": model,
            "status": "processing",
        }
        generation_result = self._create_generation_result()
        response_state = self._create_response_state()
        response_state["base_url"] = (base_url_override or "").strip().rstrip(
            "/"
        ) or None
        request_log_state: Dict[str, Any] = {"id": None, "progress": 0}

        # 防止并发链路复用到上一次请求的指纹上下文
        if hasattr(self.flow_client, "clear_request_fingerprint"):
            self.flow_client.clear_request_fingerprint()

        # 1. 验证模型
        if model not in MODEL_CONFIG:
            error_msg = f"不支持的模型: {model}"
            debug_logger.log_error(error_msg)
            record_generation_result("unknown", "invalid", time.time() - start_time)
            yield self._create_error_response(error_msg, status_code=400)
            return

        model_config = MODEL_CONFIG[model]
        if model_config.get("deprecated"):
            replacement = model_config.get("replacement") or "omni-1.2-flash"
            error_msg = (
                f"Model '{model}' has been deprecated by Google Flow "
                f"(DEPRECATED_MODEL_KEY). Use '{replacement}' instead."
            )
            debug_logger.log_warning(f"[GENERATION] {error_msg}")
            record_generation_result(
                model_config["type"], "invalid", time.time() - start_time
            )
            yield self._create_error_response(error_msg, status_code=410)
            return

        generation_type = model_config["type"]
        video_type_for_op = model_config.get("video_type", "")
        request_operation = (
            "extend_video"
            if video_type_for_op == "extend"
            else f"generate_{generation_type}"
        )
        prompt_for_log = (
            prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
        )
        request_payload = {
            "model": model,
            "prompt": prompt_for_log,
            "has_images": images is not None and len(images) > 0,
        }
        debug_logger.log_info(
            f"[GENERATION] 开始生成 - 模型: {model}, 类型: {generation_type}, Prompt: {prompt[:50]}..."
        )

        extend_origin = (
            await self._get_video_media_origin(video_media_id)
            if video_media_id and video_type_for_op == "extend"
            else None
        )
        required_token_id = None
        if project_id_override or project_name_override:
            try:
                project = await self.token_manager.find_generation_project(
                    project_id_override, project_name_override
                )
            except ValueError as exc:
                yield self._create_error_response(str(exc), status_code=400)
                return
            if project:
                project_id_override = project.project_id
                required_token_id = project.token_id
            if extend_origin:
                origin_token_id, origin_project_id = extend_origin
                if project_id_override != origin_project_id or (
                    origin_token_id is not None
                    and required_token_id is not None
                    and required_token_id != origin_token_id
                ):
                    yield self._create_error_response(
                        "指定项目与续写视频的来源项目或账号不一致", status_code=400
                    )
                    return
                required_token_id = required_token_id or origin_token_id

        # 向用户展示开始信息
        if stream:
            yield self._create_stream_chunk(
                f"✨ {'视频' if generation_type == 'video' else '图片'}生成任务已启动\n",
                role="assistant",
            )
            request_log_state["id"] = await self._log_request(
                token_id=None,
                operation=request_operation,
                request_data=request_payload,
                response_data={
                    "status": "processing",
                    "status_text": "started",
                    "progress": 0,
                    "request_id": request_id,
                },
                status_code=102,
                duration=0,
                status_text="started",
                progress=0,
            )

        # 2. 选择Token（账号配额耗尽时自动切换到其他账号重试）
        failed_token_ids: set = set()
        last_failover_error: Optional[str] = None
        failover_summary: List[str] = []
        risk_failures = 0
        for token_attempt in range(MAX_TOKEN_FAILOVER_ATTEMPTS):
            token = None
            generation_result = self._create_generation_result()
            pending_token_state = {"active": False}
            if token_attempt > 0 and hasattr(
                self.flow_client, "clear_request_fingerprint"
            ):
                self.flow_client.clear_request_fingerprint()
            # 选择本次尝试的 Token
            debug_logger.log_info(f"[GENERATION] 正在选择可用Token...")
            token_select_started_at = time.time()

            probe_lease: Dict[str, Any] = {}
            if generation_type != "video":
                token = await self.load_balancer.select_token(
                    for_image_generation=True,
                    required_token_id=required_token_id,
                    model=model,
                    reserve=False,
                    enforce_concurrency_filter=False,
                    track_pending=True,
                    exclude_token_ids=failed_token_ids,
                    skip_quota_exhausted=True,
                    allow_quota_probe=(token_attempt == 0),
                    probe_lease_out=probe_lease,
                )
            else:
                token = await self.load_balancer.select_token(
                    for_video_generation=True,
                    required_token_id=required_token_id,
                    model=model,
                    reserve=False,
                    enforce_concurrency_filter=False,
                    track_pending=True,
                    exclude_token_ids=failed_token_ids,
                    preferred_token_id=extend_origin[0] if extend_origin else None,
                    skip_quota_exhausted=True,
                    allow_quota_probe=(token_attempt == 0),
                    probe_lease_out=probe_lease,
                )
            perf_trace["token_select_ms"] = int(
                (time.time() - token_select_started_at) * 1000
            )

            if not token:
                error_msg = "指定项目所属账号不可用" if required_token_id is not None else None
                if not error_msg and self.load_balancer and hasattr(
                    self.load_balancer, "get_unavailable_reason"
                ):
                    error_msg = await self.load_balancer.get_unavailable_reason(
                        for_image_generation=(generation_type != "video"),
                        for_video_generation=(generation_type == "video"),
                        model=model,
                    )
                if not error_msg:
                    error_msg = self._get_no_token_error_message(generation_type)
                if last_failover_error:
                    error_msg = (
                        f"{last_failover_error}（已尝试 {len(failed_token_ids)} 个账号均失败: "
                        f"{', '.join(failover_summary)}；没有其他可切换的账号）"
                    )
                debug_logger.log_error(f"[GENERATION] {error_msg}")
                record_generation_result(
                    generation_type, "no_token", time.time() - start_time
                )
                await self._log_request(
                    token_id=None,
                    operation=request_operation,
                    request_data=request_payload,
                    response_data={"error": error_msg, "performance": perf_trace},
                    status_code=503,
                    duration=time.time() - start_time,
                    log_id=request_log_state.get("id"),
                    status_text="failed",
                    progress=request_log_state.get("progress", 0),
                )
                if stream:
                    yield self._create_stream_chunk(f"错误: {error_msg}\n")
                yield self._create_error_response(error_msg, status_code=503)
                return

            selected_token_id = token.id
            is_quota_probe = bool(probe_lease.get("lease_token"))
            debug_logger.log_info(f"[GENERATION] 已选择Token: {token.id} ({token.email})")
            pending_token_state["active"] = True
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="token_selected",
                progress=8,
                response_extra={"token_email": token.email},
            )

            try:
                # 3. 确保AT有效
                debug_logger.log_info(f"[GENERATION] 检查Token AT有效性...")
                if stream:
                    yield self._create_stream_chunk("初始化生成环境...\n")

                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text="token_ready",
                    progress=15,
                )
                ensure_at_started_at = time.time()
                token = await self.token_manager.ensure_valid_token(token)
                perf_trace["ensure_at_ms"] = int(
                    (time.time() - ensure_at_started_at) * 1000
                )
                if not token:
                    error_msg = "Token AT无效或刷新失败"
                    debug_logger.log_error(f"[GENERATION] {error_msg}")
                    record_generation_result(
                        generation_type, "failed", time.time() - start_time
                    )
                    if stream:
                        yield self._create_stream_chunk(f"错误: {error_msg}\n")
                    yield self._create_error_response(error_msg, status_code=503)
                    return

                # 4. 确保Project存在
                debug_logger.log_info(f"[GENERATION] 检查/创建Project...")

                if not supports_model_for_tier(model, token.user_paygate_tier):
                    required_tier = get_required_paygate_tier_for_model(model)
                    error_msg = (
                        "当前模型需要 "
                        + get_paygate_tier_label(required_tier)
                        + " 账号: "
                        + model
                    )
                    debug_logger.log_error(f"[GENERATION] {error_msg}")
                    record_generation_result(
                        generation_type, "failed", time.time() - start_time
                    )
                    if stream:
                        yield self._create_stream_chunk(f"错误: {error_msg}\n")
                    yield self._create_error_response(error_msg, status_code=403)
                    return

                ensure_project_started_at = time.time()
                if project_id_override or project_name_override:
                    project_id, _, _ = await self.token_manager.resolve_or_create_project(
                        token.id,
                        project_id=project_id_override,
                        project_name=project_name_override,
                    )
                    required_token_id = token.id
                else:
                    project_id = await self.token_manager.ensure_project_exists(token.id)
                if extend_origin:
                    origin_token_id, origin_project_id = extend_origin
                    if origin_token_id is None or origin_token_id == token.id:
                        project_id = origin_project_id or project_id
                    else:
                        debug_logger.log_warning(
                            f"[VIDEO_ORIGIN] Extend media {video_media_id} belongs to token {origin_token_id}, "
                            f"which is unavailable; falling back to token {token.id} with project {project_id}"
                        )
                perf_trace["ensure_project_ms"] = int(
                    (time.time() - ensure_project_started_at) * 1000
                )
                debug_logger.log_info(f"[GENERATION] Project ID: {project_id}")
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text="project_ready",
                    progress=22,
                    response_extra={"project_id": project_id},
                )
                prefill_action = (
                    "IMAGE_GENERATION" if generation_type != "video" else "VIDEO_GENERATION"
                )
                await self.flow_client.prefill_remote_browser_pool(
                    project_id=project_id,
                    action=prefill_action,
                    token_id=token.id,
                )

                # 5. 根据类型处理
                generation_pipeline_started_at = time.time()
                if generation_type == "image":
                    debug_logger.log_info(f"[GENERATION] 开始图片生成流程...")
                    async for chunk in self._handle_image_generation(
                        token,
                        project_id,
                        model_config,
                        prompt,
                        images,
                        stream,
                        perf_trace=perf_trace,
                        generation_result=generation_result,
                        response_state=response_state,
                        request_log_state=request_log_state,
                        pending_token_state=pending_token_state,
                        thinking_level=thinking_level,
                        segment_edits=segment_edits,
                        image_count=image_count,
                        is_quota_probe=is_quota_probe,
                    ):
                        yield chunk
                elif generation_type == "svg":
                    debug_logger.log_info(f"[GENERATION] 开始分层 SVG 生成流程...")
                    async for chunk in self._handle_svg_generation(
                        token,
                        project_id,
                        prompt,
                        images,
                        stream,
                        aspect_ratio=aspect_ratio_override,
                        generation_result=generation_result,
                        response_state=response_state,
                    ):
                        yield chunk
                elif generation_type == "layers":
                    debug_logger.log_info(f"[GENERATION] 开始图像拆图层流程...")
                    async for chunk in self._handle_layers_generation(
                        token,
                        project_id,
                        prompt,
                        images,
                        stream,
                        generation_result=generation_result,
                        response_state=response_state,
                    ):
                        yield chunk
                elif generation_type == "segments":
                    debug_logger.log_info(f"[GENERATION] 开始图像对象分割流程...")
                    async for chunk in self._handle_segments_generation(
                        token,
                        project_id,
                        images,
                        stream,
                        generation_result=generation_result,
                        response_state=response_state,
                    ):
                        yield chunk
                else:  # video
                    debug_logger.log_info(f"[GENERATION] 开始视频生成流程...")
                    async for chunk in self._handle_video_generation(
                        token,
                        project_id,
                        model_config,
                        prompt,
                        images,
                        stream,
                        perf_trace=perf_trace,
                        generation_result=generation_result,
                        response_state=response_state,
                        request_log_state=request_log_state,
                        pending_token_state=pending_token_state,
                        video_media_id=video_media_id,
                        source_videos=source_videos,
                        is_quota_probe=is_quota_probe,
                    ):
                        yield chunk
                perf_trace["generation_pipeline_ms"] = int(
                    (time.time() - generation_pipeline_started_at) * 1000
                )

                # 6. 记录使用
                if not generation_result.get("success"):
                    error_msg = generation_result.get("error_message") or "生成未成功完成"
                    debug_logger.log_warning(
                        f"[GENERATION] 生成未成功，不扣次数: {error_msg}"
                    )
                    policy_refused = (
                        generation_result.get("error_code") == "content_policy_violation"
                        or is_content_policy_error(error_msg)
                    )
                    failure_status = (
                        400
                        if policy_refused
                        else generation_result.get("status_code", 500)
                    )
                    failure_error_code = generation_result.get("error_code") or (
                        "content_policy_violation"
                        if policy_refused
                        else "generation_failed"
                    )
                    if (
                        token
                        and generation_result.get("count_token_error", True)
                        and not policy_refused
                    ):
                        await self.token_manager.record_error(token.id)
                    duration = time.time() - start_time
                    record_generation_result(generation_type, "failed", duration)
                    perf_trace["status"] = "failed"
                    perf_trace["total_ms"] = int(duration * 1000)
                    perf_trace["error"] = error_msg
                    prompt_for_log = (
                        prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                    )
                    await self._log_request(
                        token.id if token else None,
                        request_operation,
                        request_payload,
                        {"error": error_msg, "performance": perf_trace},
                        failure_status,
                        duration,
                        log_id=request_log_state.get("id"),
                        status_text="failed",
                        progress=request_log_state.get("progress", 0),
                    )
                    if not generation_result.get("error_emitted"):
                        if stream:
                            yield self._create_stream_chunk(f"错误: {error_msg}\n")
                        yield self._create_error_response(
                            error_msg,
                            status_code=failure_status,
                            error_code=failure_error_code,
                        )
                    return

                is_video = generation_type == "video"
                await self.token_manager.record_usage(token.id, is_video=is_video)

                # 重置错误计数 (请求成功时清空连续错误计数)
                await self.token_manager.record_success(token.id)
                success_scope = "video" if is_video else "image"
                if hasattr(self.load_balancer, "clear_token_quota_exhausted"):
                    self.load_balancer.clear_token_quota_exhausted(
                        token.id, success_scope, model=model
                    )
                elif hasattr(self.load_balancer, "clear_quota_cooldown"):
                    self.load_balancer.clear_quota_cooldown(token.id, success_scope)

                debug_logger.log_info(f"[GENERATION] ✅ 生成成功完成")

                # 7. 记录成功日志
                duration = time.time() - start_time
                record_generation_result(generation_type, "success", duration)
                perf_trace["status"] = "success"
                perf_trace["total_ms"] = int(duration * 1000)
                # 日志中保留更完整的 prompt，避免管理页只看到过短内容
                prompt_for_log = (
                    prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                )

                # 构建响应数据，包含生成的URL
                response_data = {
                    "status": "success",
                    "model": model,
                    "prompt": prompt_for_log,
                    "performance": perf_trace,
                }

                # 添加生成的URL（如果有）
                if response_state.get("url"):
                    response_data["url"] = response_state["url"]
                if response_state.get("generated_assets"):
                    response_data["generated_assets"] = response_state["generated_assets"]
                image_perf = (
                    perf_trace.get("image_generation", {})
                    if isinstance(perf_trace, dict)
                    else {}
                )
                video_perf = (
                    perf_trace.get("video_generation", {})
                    if isinstance(perf_trace, dict)
                    else {}
                )
                debug_logger.log_info(
                    f"[PERF] [{request_id}] total={perf_trace.get('total_ms', 0)}ms, "
                    f"select={perf_trace.get('token_select_ms', 0)}ms, "
                    f"ensure_at={perf_trace.get('ensure_at_ms', 0)}ms, "
                    f"project={perf_trace.get('ensure_project_ms', 0)}ms, "
                    f"pipeline={perf_trace.get('generation_pipeline_ms', 0)}ms, "
                    f"slot_wait={image_perf.get('slot_wait_ms', 0)}ms, "
                    f"launch_queue={image_perf.get('launch_queue_wait_ms', 0)}ms, "
                    f"launch_stagger={image_perf.get('launch_stagger_wait_ms', 0)}ms, "
                    f"video_slot_wait={video_perf.get('slot_wait_ms', 0)}ms"
                )

                await self._log_request(
                    token.id,
                    request_operation,
                    request_payload,
                    response_data,
                    200,
                    duration,
                    log_id=request_log_state.get("id"),
                    status_text="completed",
                    progress=100,
                )

            except asyncio.CancelledError:
                error_msg = "生成已取消: 客户端连接已断开"
                debug_logger.log_warning(f"[GENERATION] ⚠️ {error_msg}")
                duration = time.time() - start_time
                record_generation_result(
                    generation_type or "unknown", "cancelled", duration
                )
                perf_trace["status"] = "failed"
                perf_trace["total_ms"] = int(duration * 1000)
                perf_trace["error"] = error_msg
                prompt_for_log = (
                    prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                )
                await self._log_request(
                    token.id if token else None,
                    request_operation if generation_type else "generate_unknown",
                    request_payload if "request_payload" in locals() else {"model": model},
                    {"error": error_msg, "performance": perf_trace},
                    499,
                    duration,
                    log_id=request_log_state.get("id"),
                    status_text="failed",
                    progress=request_log_state.get("progress", 0),
                )
                raise
            except Exception as e:
                error_msg = f"生成失败: {str(e)}"
                debug_logger.log_error(f"[GENERATION] 生成失败: {error_msg}")
                policy_refused = is_content_policy_error(e)
                is_quota_error = self._is_quota_exhausted_error(e)
                if (
                    token
                    and not policy_refused
                    and (is_quota_error or self._is_unusual_activity_error(e))
                    # 提交结果不确定时换号可能导致重复生成
                    and not getattr(e, "submission_uncertain", False)
                    and not getattr(e, "outcome_unknown", False)
                ):
                    scope = "image" if generation_type != "video" else "video"
                    if is_quota_error:
                        is_per_model_daily = self._is_per_model_daily_quota_error(e)
                        if not getattr(e, "pre_upload_skip", False):
                            if is_per_model_daily:
                                if hasattr(
                                    self.load_balancer, "mark_token_quota_exhausted"
                                ):
                                    self.load_balancer.mark_token_quota_exhausted(
                                        token.id,
                                        scope,
                                        model=model,
                                    )
                                else:
                                    self.load_balancer.mark_quota_cooldown(
                                        token.id, scope, model=model
                                    )
                            else:
                                credits = await self._refresh_token_credits(token)
                                self.load_balancer.mark_quota_cooldown(
                                    token.id, scope, credits=credits
                                )
                        failover_reason = (
                            "每日模型限额" if is_per_model_daily else "配额耗尽"
                        )
                        failover_notice = "当前账号配额已用尽，正在切换其他账号重试...\n"
                    else:
                        risk_failures += 1
                        self.load_balancer.mark_risk_cooldown(token.id, scope)
                        failover_reason = "触发风控"
                        failover_notice = "当前账号触发风控，正在切换其他账号重试...\n"
                    failed_token_ids.add(token.id)
                    last_failover_error = error_msg
                    failover_summary.append(f"#{token.id} {failover_reason}")
                    perf_trace.setdefault("token_failovers", []).append(
                        {"token_id": token.id, "error": str(e)[:200]}
                    )
                    if (
                        required_token_id is None
                        and token_attempt < MAX_TOKEN_FAILOVER_ATTEMPTS - 1
                        and risk_failures < MAX_RISK_FAILOVER_ATTEMPTS
                    ):
                        debug_logger.log_warning(
                            f"[GENERATION] Token {token.id} {failover_reason}，切换账号重试 "
                            f"({token_attempt + 2}/{MAX_TOKEN_FAILOVER_ATTEMPTS})"
                        )
                        if stream:
                            yield self._create_stream_chunk(failover_notice)
                        continue
                    if len(failover_summary) > 1:
                        error_msg = (
                            f"{error_msg}（已尝试 {len(failed_token_ids)} 个账号均失败: "
                            f"{', '.join(failover_summary)}）"
                        )
                if token:
                    if self._should_count_token_error(e):
                        await self.token_manager.record_error(token.id)
                    else:
                        debug_logger.log_info(
                            f"[GENERATION] 跳过 token 错误计数: token_id={token.id}, reason={str(e)[:200]}"
                        )

                # 先将最终失败状态落库，再返回错误响应，避免日志停在 102。
                final_status_code = 400 if policy_refused else 500
                final_error_code = (
                    "content_policy_violation"
                    if policy_refused
                    else "generation_failed"
                )
                duration = time.time() - start_time
                record_generation_result(generation_type or "unknown", "failed", duration)
                perf_trace["status"] = "failed"
                perf_trace["total_ms"] = int(duration * 1000)
                perf_trace["error"] = error_msg
                prompt_for_log = (
                    prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                )
                await self._log_request(
                    token.id if token else None,
                    request_operation if generation_type else "generate_unknown",
                    request_payload if "request_payload" in locals() else {"model": model},
                    {"error": error_msg, "performance": perf_trace},
                    final_status_code,
                    duration,
                    log_id=request_log_state.get("id"),
                    status_text="failed",
                    progress=request_log_state.get("progress", 0),
                )
                if stream:
                    yield self._create_stream_chunk(f"错误: {error_msg}\n")
                yield self._create_error_response(
                    error_msg,
                    status_code=final_status_code,
                    error_code=final_error_code,
                )
            finally:
                if token is not None and hasattr(self.token_manager, "persist_rotated_cookies"):
                    try:
                        await self.token_manager.persist_rotated_cookies(token)
                    except Exception:
                        pass
                if (
                    probe_lease.get("lease_token") is not None
                    and self.load_balancer
                    and hasattr(self.load_balancer, "release_quota_probe")
                ):
                    self.load_balancer.release_quota_probe(
                        selected_token_id,
                        scope="video" if generation_type == "video" else "image",
                        model=model,
                        lease_token=probe_lease.get("lease_token"),
                        qkeys=probe_lease.get("qkeys"),
                    )
                if pending_token_state.get("active") and token and self.load_balancer:
                    await self.load_balancer.release_pending(
                        token.id,
                        for_image_generation=(generation_type != "video"),
                        for_video_generation=(generation_type == "video"),
                    )
                    pending_token_state["active"] = False

            # 本次尝试已成功或以非切换类错误结束
            break

    def _get_no_token_error_message(self, generation_type: str) -> str:
        """获取无可用Token时的详细错误信息"""
        if generation_type != "video":
            return "没有可用的Token进行图片生成。所有Token都处于禁用、冷却、锁定或已过期状态。"
        else:
            return "没有可用的Token进行视频生成。所有Token都处于禁用、冷却、配额耗尽或已过期状态。"

    @staticmethod
    def _is_quota_exhausted_error(error: Exception) -> bool:
        """账号配额或单模型每日配额耗尽：换一个账号通常可以成功。"""
        text = str(error or "").lower()
        return any(marker in text for marker in QUOTA_EXHAUSTED_ERROR_MARKERS)

    @staticmethod
    def _is_per_model_daily_quota_error(error: Exception) -> bool:
        """判断是否为按模型隔离的每日配额耗尽错误。"""
        text = str(error or "").lower()
        return any(marker in text for marker in PER_MODEL_DAILY_QUOTA_ERROR_MARKERS)

    def _raise_if_token_quota_exhausted_before_upload(
        self,
        token,
        scope: str,
        *,
        model: Optional[str] = None,
        is_quota_probe: bool = False,
    ) -> None:
        """参考图/视频上传前快速检查：若该账号已进入配额冷却，跳过昂贵上传并立即触发换号。"""
        if is_quota_probe:
            return
        lb = getattr(self, "load_balancer", None)
        if lb is None or not hasattr(lb, "is_token_quota_exhausted"):
            return
        credits = getattr(token, "credits", None)
        if hasattr(lb, "get_token_quota_exhausted_keys"):
            active_keys = lb.get_token_quota_exhausted_keys(
                token.id,
                scope,
                model=model,
                credits=credits,
            )
            if isinstance(active_keys, (list, tuple, set)):
                if not active_keys:
                    return
                has_model_bucket_key = any(
                    isinstance(key, tuple) and len(key) >= 2 and ":" in str(key[1])
                    for key in active_keys
                )
                if has_model_bucket_key:
                    skip_err = RuntimeError(
                        "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED (pre-upload cooldown skip)"
                    )
                else:
                    skip_err = RuntimeError(
                        "PUBLIC_ERROR_USER_QUOTA_REACHED (pre-upload cooldown skip)"
                    )
                skip_err.pre_upload_skip = True
                raise skip_err
        if (
            lb.is_token_quota_exhausted(
                token.id,
                scope,
                model=model,
                credits=credits,
            )
            is True
        ):
            skip_err = RuntimeError(
                "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED (pre-upload cooldown skip)"
            )
            skip_err.pre_upload_skip = True
            raise skip_err

    async def _refresh_token_credits(self, token) -> Optional[int]:
        """配额耗尽后刷新并落库余额，作为冷却解除的基准；失败时退回已知余额。"""
        try:
            return int(
                await asyncio.wait_for(
                    self.token_manager.refresh_credits(token.id, raise_on_error=True),
                    timeout=15,
                )
            )
        except Exception as e:
            debug_logger.log_warning(
                f"[GENERATION] 刷新 Token {token.id} 余额失败: {str(e)[:200]}"
            )
            credits = getattr(token, "credits", None)
            return credits if isinstance(credits, int) else None

    @staticmethod
    def _is_unusual_activity_error(error: Exception) -> bool:
        """账号/IP 被风控拒绝：提交被拒、未创建任务，换一个账号通常可以成功。"""
        return "public_error_unusual_activity" in str(error or "").lower()

    def _should_count_token_error(self, error: Any) -> bool:
        """判断失败是否应计入 token 连续错误。

        reCAPTCHA 获取失败、验证码供应商错误、打码资源不足等问题通常不是账号本身异常；
        若将其纳入连续错误，会在回归测试或代理波动时把 token 自动打成 inactive。
        """
        if isinstance(error, (ImageResultError, TimeoutError, ConnectionError)):
            return False
        if is_content_policy_error(error):
            return False

        error_text = str(error or "").strip().lower()
        if not error_text:
            return True

        # Flow 客户端会把部分底层网络异常包装为带错误码的文本。
        if re.search(r"curl: \((?:5|6|7|28|35|52|56|60|97)\)", error_text):
            return False
        non_token_fault_markers = (
            "tunnel connection failed",
            "connect tunnel failed",
            "could not resolve host",
            "could not resolve proxy",
            "proxyerror",
            "connection reset by peer",
            "connection refused",
            "empty reply from server",
            "ssl_error_syscall",
            "connection timed out",
            "operation timed out",
            "视频生成超时",
            "视频状态查询超时",
            "failed to obtain recaptcha token",
            "recaptcha evaluation failed",
            "recaptcha 验证失败",
            "recaptcha 错误",
            "public_error_unusual_activity",
            *QUOTA_EXHAUSTED_ERROR_MARKERS,
            "too much traffic",
            "error_no_slot_available",
            "打码服务资源不足",
            "打码服务资源阻塞",
            "yescaptcha",
            "flow2api_team",
            "capsolver",
            "captcharun",
            "twocaptcha",
            "2captcha",
            "capmonster",
            "ezcaptcha",
            "deprecated_model_key",
        )
        if any(marker in error_text for marker in non_token_fault_markers):
            return False

        if "没有可用的token进行" in error_text:
            return False

        return True

    @staticmethod
    def _cache_uploaded_image_l1(
        cache_key: Tuple[int, str, str],
        media_id: str,
        *,
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        _UPLOADED_IMAGE_CACHE.pop(cache_key, None)
        _UPLOADED_IMAGE_CACHE[cache_key] = (media_id, ts)
        while len(_UPLOADED_IMAGE_CACHE) > _UPLOADED_IMAGE_CACHE_MAX:
            _UPLOADED_IMAGE_CACHE.popitem(last=False)

    async def _persist_rotated_upload_cookies(
        self,
        *,
        token,
        original_cookies: str,
        batch_snapshots: Optional[set[str]] = None,
    ) -> None:
        token_id = getattr(token, "id", None)
        getter = getattr(self.flow_client, "get_updated_flow_cookies", None)
        if not token_id or not original_cookies or getter is None:
            return
        try:
            updated = str(getter(original_cookies) or "").strip()
            if not updated or updated == original_cookies:
                return
            async with _get_upload_cookie_persist_lock(token_id):
                current = str(token.google_cookies or "").strip()
                if current == updated:
                    return
                if current != original_cookies:
                    # Never rebase onto a snapshot supplied outside this upload batch.
                    if not batch_snapshots or current not in batch_snapshots:
                        return
                    updated = _merge_upload_cookie_changes(
                        original_cookies, updated, current
                    )
                    if updated == current:
                        return
                    self.flow_client._flow_cookie_storage_ctx.set((current, updated))
                saved = await self.token_manager.persist_rotated_cookies(
                    token, original_cookies=current
                )
                if saved and batch_snapshots is not None:
                    batch_snapshots.add(saved)
        except Exception as exc:
            debug_logger.log_warning(
                f"[UPLOAD_CACHE] 保存轮换 Cookie 失败: {type(exc).__name__}"
            )

    async def _upload_image_cached(
        self,
        *,
        token,
        project_id: str,
        image_bytes: bytes,
        aspect_ratio: str,
        bypass_cache: bool = False,
        batch_snapshots: Optional[set[str]] = None,
    ) -> Tuple[str, bool]:
        """Upload one reference image with L1 LRU + L2 SQLite cache + singleflight dedup."""
        ttl_seconds = _get_upload_cache_ttl_seconds()
        token_id = getattr(token, "id", None)
        normalized_project_id = str(project_id or "").strip()
        can_key = token_id is not None and bool(normalized_project_id)
        cache_enabled = can_key and ttl_seconds > 0
        image_sha256 = _upload_image_digest(token, image_bytes) if can_key else ""
        cache_key: Optional[Tuple[int, str, str]] = (
            (int(token_id), normalized_project_id, image_sha256) if can_key else None
        )
        loop = asyncio.get_running_loop()

        future = None
        if not bypass_cache and cache_key is not None:
            while True:
                if cache_enabled:
                    cached = _UPLOADED_IMAGE_CACHE.get(cache_key)
                    if cached is not None:
                        media_id, cached_at = cached
                        if time.time() - cached_at <= ttl_seconds:
                            _UPLOADED_IMAGE_CACHE.move_to_end(cache_key)
                            return media_id, True
                        _UPLOADED_IMAGE_CACHE.pop(cache_key)

                inflight = _UPLOADED_IMAGE_INFLIGHT.get(cache_key)
                if inflight is None or inflight.get_loop() is not loop:
                    # Reserve before reading SQLite so concurrent callers share the lookup too.
                    future = loop.create_future()
                    _UPLOADED_IMAGE_INFLIGHT[cache_key] = future
                    break
                media_id = await asyncio.shield(inflight)
                if media_id is not _SINGLEFLIGHT_OWNER_CANCELLED:
                    return media_id, True

        db = getattr(self, "db", None)
        original_cookies = None
        try:
            if cache_enabled and not bypass_cache and hasattr(db, "get_uploaded_image_cache"):
                try:
                    entry = await db.get_uploaded_image_cache(
                        *cache_key, max_age_seconds=ttl_seconds, include_updated_at=True
                    )
                except Exception as exc:
                    debug_logger.log_warning(
                        f"[UPLOAD_CACHE] 读取上传缓存失败，将重新上传: {type(exc).__name__}"
                    )
                else:
                    if entry:
                        media_id, updated_at = entry
                        self._cache_uploaded_image_l1(cache_key, media_id, now=updated_at)
                        future.set_result(media_id)
                        return media_id, True

            original_cookies = str(getattr(token, "google_cookies", None) or "").strip()
            media_id = await self.flow_client.upload_image(
                token.at,
                image_bytes,
                aspect_ratio,
                project_id=project_id,
                token_id=token_id,
                google_cookies=original_cookies or None,
            )
            if cache_enabled and cache_key is not None and media_id:
                self._cache_uploaded_image_l1(cache_key, media_id)
                if hasattr(db, "upsert_uploaded_image_cache"):
                    try:
                        await db.upsert_uploaded_image_cache(
                            int(token_id),
                            normalized_project_id,
                            image_sha256,
                            media_id,
                        )
                    except Exception as exc:
                        debug_logger.log_warning(
                            f"[UPLOAD_CACHE] 写入上传缓存失败: {type(exc).__name__}"
                        )
            if future is not None:
                future.set_result(media_id)
            return media_id, False
        except asyncio.CancelledError:
            if future is not None:
                future.set_result(_SINGLEFLIGHT_OWNER_CANCELLED)
            raise
        except Exception as exc:
            if future is not None:
                future.set_exception(exc)
                future.exception()  # There may be no other caller awaiting this upload.
            raise
        finally:
            if future is not None and _UPLOADED_IMAGE_INFLIGHT.get(cache_key) is future:
                _UPLOADED_IMAGE_INFLIGHT.pop(cache_key)
            if original_cookies:
                await self._persist_rotated_upload_cookies(
                    token=token,
                    original_cookies=original_cookies,
                    batch_snapshots=batch_snapshots,
                )

    async def _upload_images_parallel(
        self,
        *,
        token,
        project_id: str,
        images: List[bytes],
        aspect_ratio: str,
        bypass_cache: bool = False,
        concurrency_override: Optional[int] = None,
        stats: Optional[Dict[str, int]] = None,
    ) -> Tuple[List[str], int, int]:
        """Upload images concurrently with bounded semaphore & in-request sha256 dedup
        while strictly preserving input index order."""
        if not images:
            if stats is not None:
                stats["cache_hits"] = 0
                stats["cache_misses"] = 0
                stats["in_request_dedup_hits"] = 0
            return [], 0, 0

        concurrency = (
            max(1, min(8, int(concurrency_override)))
            if concurrency_override is not None
            else _get_upload_concurrency()
        )
        semaphore = asyncio.Semaphore(concurrency)

        batch_snapshots = set()

        async def _upload_unique(image_bytes: bytes) -> Tuple[str, bool]:
            async with semaphore:
                return await self._upload_image_cached(
                    token=token,
                    project_id=project_id,
                    image_bytes=image_bytes,
                    aspect_ratio=aspect_ratio,
                    bypass_cache=bypass_cache,
                    batch_snapshots=batch_snapshots,
                )

        unique_tasks = {
            image: asyncio.create_task(_upload_unique(image))
            for image in dict.fromkeys(images)
        }

        # Each task persists its own changes. Never promote a rejected snapshot
        # from a child into the caller's request context.
        tasks = list(unique_tasks.values())
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        by_image = dict(zip(unique_tasks, results))
        media_ids = [by_image[image][0] for image in images]
        cache_hits = sum(hit for _, hit in results)
        cache_misses = len(results) - cache_hits
        if stats is not None:
            stats["cache_hits"] = cache_hits
            stats["cache_misses"] = cache_misses
            stats["in_request_dedup_hits"] = len(images) - len(results)
        return media_ids, cache_hits, cache_misses

    async def _invalidate_uploaded_images(
        self,
        token,
        project_id: str,
        images: List[bytes],
    ) -> None:
        """Evict cached L1 and L2 entries for the given images on (token_id, project_id)."""
        token_id = getattr(token, "id", None)
        if token_id is None or not project_id or not images:
            return
        normalized_token_id = int(token_id)
        normalized_project_id = str(project_id).strip()
        if not normalized_project_id:
            return

        image_sha256s = list(
            dict.fromkeys(_upload_image_digest(token, img) for img in images)
        )
        for image_sha256 in image_sha256s:
            _UPLOADED_IMAGE_CACHE.pop(
                (normalized_token_id, normalized_project_id, image_sha256), None
            )

        db = getattr(self, "db", None)
        if db is not None and hasattr(db, "delete_uploaded_image_cache"):
            try:
                await db.delete_uploaded_image_cache(
                    normalized_token_id,
                    normalized_project_id,
                    image_sha256s,
                )
            except Exception as exc:
                debug_logger.log_warning(
                    f"[UPLOAD_CACHE] 清理上传缓存失败: {type(exc).__name__}"
                )

    async def _handle_image_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        perf_trace: Optional[Dict[str, Any]] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        pending_token_state: Optional[Dict[str, bool]] = None,
        thinking_level: Optional[str] = None,
        segment_edits: Optional[List[Any]] = None,
        image_count: Optional[int] = None,
        is_quota_probe: bool = False,
    ) -> AsyncGenerator:
        """处理图片生成 (同步返回)"""

        if response_state is None:
            response_state = self._create_response_state()

        image_trace: Optional[Dict[str, Any]] = None
        if isinstance(perf_trace, dict):
            image_trace = perf_trace.setdefault("image_generation", {})
            image_trace["input_image_count"] = len(images) if images else 0

        # 不在本地等待图片硬并发槽位；请求一到就直接向上游提交。
        normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)

        if image_trace is not None:
            image_trace["slot_wait_ms"] = 0

        if images and len(images) > 0:
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="uploading_images",
                progress=28,
            )
        else:
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="submitting_image",
                progress=28,
            )

        try:
            # 上传图片 (如果有)
            upload_started_at = time.time()
            upload_concurrency = _get_upload_concurrency()
            upload_cache_hits = 0
            upload_cache_misses = 0
            upload_in_request_dedup_hits = 0
            image_inputs: List[Dict[str, str]] = []

            def _build_image_inputs(media_ids: List[str]) -> List[Dict[str, str]]:
                return [
                    {
                        "name": media_id,
                        "imageInputType": (
                            "IMAGE_INPUT_TYPE_SOURCE"
                            if (segment_edits and idx == 0)
                            else "IMAGE_INPUT_TYPE_REFERENCE"
                        ),
                    }
                    for idx, media_id in enumerate(media_ids)
                ]

            if images and len(images) > 0:
                self._raise_if_token_quota_exhausted_before_upload(
                    token,
                    "image",
                    model=(
                        (
                            perf_trace.get("model")
                            if isinstance(perf_trace, dict)
                            else None
                        )
                        or model_config.get("model_name")
                    ),
                    is_quota_probe=is_quota_probe,
                )
                if stream:
                    yield self._create_stream_chunk(
                        f"上传 {len(images)} 张参考图片...\n"
                    )

                upload_stats: Dict[str, int] = {}
                media_ids, upload_cache_hits, upload_cache_misses = (
                    await self._upload_images_parallel(
                        token=token,
                        project_id=project_id,
                        images=images,
                        aspect_ratio=model_config["aspect_ratio"],
                        concurrency_override=upload_concurrency,
                        stats=upload_stats,
                    )
                )
                upload_in_request_dedup_hits = int(
                    upload_stats.get("in_request_dedup_hits") or 0
                )
                image_inputs = _build_image_inputs(media_ids)
                if stream:
                    yield self._create_stream_chunk(
                        f"已完成 {len(images)} 张参考图片准备 (缓存命中 {upload_cache_hits}/{len(images)})\n"
                    )
            if image_trace is not None:
                image_trace["upload_images_ms"] = int(
                    (time.time() - upload_started_at) * 1000
                )
                image_trace["upload_cache_hits"] = upload_cache_hits
                image_trace["upload_cache_misses"] = upload_cache_misses
                image_trace["upload_in_request_dedup_hits"] = (
                    upload_in_request_dedup_hits
                )
                image_trace["upload_concurrency"] = upload_concurrency

            # 调用生成API
            if stream:
                if images and len(images) > 0:
                    yield self._create_stream_chunk(
                        "参考图片上传完成，正在进行打码验证...\n"
                    )
                else:
                    yield self._create_stream_chunk(
                        "正在进行打码验证并提交图片生成请求...\n"
                    )

            async def _image_progress_callback(status_text: str, progress: int):
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text=status_text,
                    progress=progress,
                )

            upsample_resolution = model_config.get("upsample")
            use_native_2k = (
                upsample_resolution == "UPSAMPLE_IMAGE_RESOLUTION_2K"
                and bool(model_config.get("native_2k"))
                and get_paygate_tier_rank(normalized_tier)
                >= get_paygate_tier_rank(PAYGATE_TIER_ONE)
                and not segment_edits
            )
            extra_gen_kwargs: Dict[str, Any] = {}
            effective_thinking_level = (
                thinking_level
                if thinking_level is not None
                else model_config.get("thinking_level")
            )
            if effective_thinking_level is not None:
                extra_gen_kwargs["thinking_level"] = effective_thinking_level
            if segment_edits is not None:
                extra_gen_kwargs["segment_edits"] = segment_edits
            normalized_image_count = 1
            if image_count is not None:
                try:
                    normalized_image_count = max(1, min(4, int(image_count)))
                except (TypeError, ValueError):
                    normalized_image_count = 1
            if normalized_image_count > 1:
                extra_gen_kwargs["image_count"] = normalized_image_count

            native_2k_used = False
            async def _invoke_generate_image(
                current_image_inputs: List[Dict[str, str]],
            ):
                nonlocal native_2k_used, upsample_resolution
                if use_native_2k:
                    try:
                        res = await self.flow_client.generate_image(
                            at=token.at,
                            project_id=project_id,
                            prompt=prompt,
                            model_name=model_config["model_name"],
                            aspect_ratio=model_config["aspect_ratio"],
                            image_inputs=current_image_inputs,
                            token_id=token.id,
                            token_image_concurrency=token.image_concurrency,
                            progress_callback=_image_progress_callback,
                            google_cookies=getattr(token, "google_cookies", None),
                            image_resolution="2k",
                            **extra_gen_kwargs,
                        )
                        native_2k_used = True
                        upsample_resolution = None
                        return res
                    except Exception as native_err:
                        if (
                            _is_non_retryable_submission_error(native_err)
                            or "not found" in str(native_err).lower().replace("_", " ")
                            or _STALE_MEDIA_GRPC_NOT_FOUND_RE.search(str(native_err).lower())
                            or _is_stale_uploaded_media_error(native_err)
                        ):
                            raise
                        debug_logger.log_warning(
                            f"[GENERATION] 原生 2K 生图失败，回退默认生图 + SPrCad 2K 放大: {native_err}"
                        )
                        return await self.flow_client.generate_image(
                            at=token.at,
                            project_id=project_id,
                            prompt=prompt,
                            model_name=model_config["model_name"],
                            aspect_ratio=model_config["aspect_ratio"],
                            image_inputs=current_image_inputs,
                            token_id=token.id,
                            token_image_concurrency=token.image_concurrency,
                            progress_callback=_image_progress_callback,
                            google_cookies=getattr(token, "google_cookies", None),
                            **extra_gen_kwargs,
                        )
                return await self.flow_client.generate_image(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    model_name=model_config["model_name"],
                    aspect_ratio=model_config["aspect_ratio"],
                    image_inputs=current_image_inputs,
                    token_id=token.id,
                    token_image_concurrency=token.image_concurrency,
                    progress_callback=_image_progress_callback,
                    google_cookies=getattr(token, "google_cookies", None),
                    **extra_gen_kwargs,
                )

            generate_started_at = time.time()
            try:
                (
                    result,
                    generation_session_id,
                    upstream_trace,
                ) = await _invoke_generate_image(image_inputs)
            except Exception as gen_err:
                if (
                    images
                    and upload_cache_hits > 0
                    and _is_stale_uploaded_media_error(gen_err)
                ):
                    debug_logger.log_warning(
                        "[UPLOAD_CACHE] 参考图已失效，清理缓存并重新上传一次"
                    )
                    await self._invalidate_uploaded_images(
                        token, project_id, images
                    )
                    reupload_started_at = time.time()
                    fresh_media_ids, _, fresh_misses = (
                        await self._upload_images_parallel(
                            token=token,
                            project_id=project_id,
                            images=images,
                            aspect_ratio=model_config["aspect_ratio"],
                            bypass_cache=True,
                            concurrency_override=upload_concurrency,
                        )
                    )
                    image_inputs = _build_image_inputs(fresh_media_ids)
                    if image_trace is not None:
                        image_trace["upload_images_ms"] = int(
                            image_trace.get("upload_images_ms") or 0
                        ) + int((time.time() - reupload_started_at) * 1000)
                        image_trace["upload_cache_stale_retries"] = 1
                        image_trace["upload_cache_misses"] = (
                            int(image_trace.get("upload_cache_misses") or 0)
                            + fresh_misses
                        )
                    (
                        result,
                        generation_session_id,
                        upstream_trace,
                    ) = await _invoke_generate_image(image_inputs)
                else:
                    raise
            if image_trace is not None:
                image_trace["generate_api_ms"] = int(
                    (time.time() - generate_started_at) * 1000
                )
                image_trace["upstream_trace"] = upstream_trace
                attempts = (
                    upstream_trace.get("generation_attempts")
                    if isinstance(upstream_trace, dict)
                    else None
                )
                if isinstance(attempts, list) and attempts:
                    first_attempt = attempts[0] if isinstance(attempts[0], dict) else {}
                    image_trace["launch_queue_wait_ms"] = int(
                        first_attempt.get("launch_queue_ms") or 0
                    )
                    image_trace["launch_stagger_wait_ms"] = int(
                        first_attempt.get("launch_stagger_ms") or 0
                    )
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="image_generated",
                progress=72,
            )

            # 提取URL和mediaId (支持 1..4 张多图变体)
            media = result.get("media", [])
            image_entries: List[tuple[Optional[str], str]] = []
            for item in media if isinstance(media, list) else []:
                if not isinstance(item, dict):
                    continue
                item_url = (
                    ((item.get("image") or {}).get("generatedImage") or {}).get(
                        "fifeUrl"
                    )
                    or ""
                )
                if item_url:
                    image_entries.append((item.get("name"), str(item_url)))
            if not image_entries:
                yield self._generation_error_response(
                    generation_result, "生成结果为空", 502
                )
                return

            media_id, image_url = image_entries[0]
            origin_urls = [url for _, url in image_entries]
            response_state["generated_assets"] = {
                "type": "image",
                "origin_image_url": image_url,
            }
            if len(origin_urls) > 1:
                response_state["generated_assets"]["origin_image_urls"] = origin_urls

            # 多图放大路径 (2..4 张)
            if upsample_resolution and len(image_entries) > 1:
                upsample_started_at = time.time()
                upper_res = str(upsample_resolution).upper()
                if "8K" in upper_res or upper_res.endswith("_E"):
                    resolution_name = "8K"
                elif "4K" in upper_res:
                    resolution_name = "4K"
                else:
                    resolution_name = "2K"
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text=f"upsampling_{resolution_name.lower()}",
                    progress=82,
                )
                if stream:
                    yield self._create_stream_chunk(
                        f"正在放大 {len(image_entries)} 张图片到 {resolution_name}...\n"
                    )
                final_urls: List[str] = []
                fallback_indices: List[int] = []
                for idx_img, (entry_media_id, entry_origin_url) in enumerate(
                    image_entries, start=1
                ):
                    final_entry_url = entry_origin_url
                    if entry_media_id:
                        try:
                            encoded_image = await self.flow_client.upsample_image(
                                at=token.at,
                                project_id=project_id,
                                media_id=entry_media_id,
                                target_resolution=upsample_resolution,
                                user_paygate_tier=normalized_tier,
                                session_id=generation_session_id,
                                token_id=token.id,
                                google_cookies=getattr(token, "google_cookies", None),
                            )
                            if encoded_image:
                                if str(encoded_image).startswith("https://"):
                                    final_entry_url = str(encoded_image)
                                else:
                                    try:
                                        cached_filename = (
                                            await self.file_cache.cache_base64_image(
                                                encoded_image, resolution_name
                                            )
                                        )
                                        final_entry_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                                    except Exception as cache_err:
                                        debug_logger.log_error(
                                            f"Failed to cache upscaled variant {idx_img}: {cache_err}"
                                        )
                                        final_entry_url = (
                                            f"data:image/jpeg;base64,{encoded_image}"
                                        )
                        except Exception as up_err:
                            debug_logger.log_warning(
                                f"[UPSAMPLE] 变体 #{idx_img} 放大失败，回退原图: {up_err}"
                            )
                    if final_entry_url == entry_origin_url:
                        fallback_indices.append(idx_img - 1)
                        if stream:
                            yield self._create_stream_chunk(
                                f"第 {idx_img} 张图片放大失败，已返回原图。\n"
                            )
                    if final_entry_url == entry_origin_url and config.cache_enabled:
                        try:
                            cached_filename = await self.file_cache.download_and_cache(
                                entry_origin_url, "image"
                            )
                            final_entry_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                        except Exception as cache_err:
                            debug_logger.log_error(
                                f"Failed to cache variant {idx_img}: {cache_err}"
                            )
                    final_urls.append(final_entry_url)
                if image_trace is not None:
                    image_trace["upsample_ms"] = int(
                        (time.time() - upsample_started_at) * 1000
                    )
                response_state["url"] = final_urls[0]
                response_state["urls"] = final_urls
                response_state["generated_assets"] = {
                    "type": "image",
                    "origin_image_url": image_url,
                    "origin_image_urls": origin_urls,
                    "final_image_url": final_urls[0],
                    "final_image_urls": final_urls,
                }
                if fallback_indices:
                    response_state["generated_assets"]["upscaled_image"] = {
                        "requested_resolution": resolution_name,
                        "failed": True,
                        "delivery_mode": (
                            "origin_fallback" if len(fallback_indices) == len(final_urls)
                            else "partial_fallback"
                        ),
                        "fallback_indices": fallback_indices,
                    }
                else:
                    response_state["generated_assets"]["upscaled_image"] = {
                        "resolution": resolution_name,
                        "urls": final_urls,
                    }
                self._mark_generation_succeeded(generation_result)
                markdown_output = "\n\n".join(
                    f"![Generated Image]({u})" for u in final_urls
                )
                if stream:
                    yield self._create_stream_chunk(
                        markdown_output, finish_reason="stop"
                    )
                else:
                    yield self._create_completion_response(
                        final_urls, media_type="image"
                    )
                return

            # 检查是否需要 upsample (单图; 原生 2K 成功时跳过 SPrCad)
            if upsample_resolution and media_id:
                upsample_started_at = time.time()
                upper_res = str(upsample_resolution).upper()
                if "8K" in upper_res or upper_res.endswith("_E"):
                    resolution_name = "8K"
                elif "4K" in upper_res:
                    resolution_name = "4K"
                else:
                    resolution_name = "2K"
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text=f"upsampling_{resolution_name.lower()}",
                    progress=82,
                )
                if stream:
                    yield self._create_stream_chunk(
                        f"正在放大图片到 {resolution_name}...\n"
                    )

                # 4K/2K 图片重试逻辑 - 使用配置的最大重试次数
                max_retries = config.flow_max_retries
                for retry_attempt in range(max_retries):
                    try:
                        # 调用 upsample API
                        encoded_image = await self.flow_client.upsample_image(
                            at=token.at,
                            project_id=project_id,
                            media_id=media_id,
                            target_resolution=upsample_resolution,
                            user_paygate_tier=normalized_tier,
                            session_id=generation_session_id,
                            token_id=token.id,
                            google_cookies=getattr(token, "google_cookies", None),
                        )

                        if encoded_image:
                            debug_logger.log_info(
                                f"[UPSAMPLE] 图片已放大到 {resolution_name}"
                            )

                            if stream:
                                yield self._create_stream_chunk(
                                    f"✅ 图片已放大到 {resolution_name}\n"
                                )

                            # 2K/4K 图片统一落盘为真实文件，日志里只保留链接。
                            response_state["generated_assets"] = {
                                "type": "image",
                                "origin_image_url": image_url,
                                "upscaled_image": {"resolution": resolution_name},
                            }

                            if str(encoded_image).startswith("https://"):
                                response_state["url"] = encoded_image
                                response_state["generated_assets"]["upscaled_image"][
                                    "url"
                                ] = encoded_image
                                response_state["generated_assets"]["upscaled_image"][
                                    "delivery_mode"
                                ] = "frontend_url"
                                self._mark_generation_succeeded(generation_result)
                                if stream:
                                    yield self._create_stream_chunk(
                                        f"![Generated Image]({encoded_image})",
                                        finish_reason="stop",
                                    )
                                else:
                                    yield self._create_completion_response(
                                        encoded_image,
                                        media_type="image",
                                    )
                                if image_trace is not None:
                                    image_trace["upsample_ms"] = int(
                                        (time.time() - upsample_started_at) * 1000
                                    )
                                return

                            try:
                                await self._update_request_log_progress(
                                    request_log_state,
                                    token_id=token.id,
                                    status_text="caching_image",
                                    progress=90,
                                )
                                if stream:
                                    yield self._create_stream_chunk(
                                        f"缓存 {resolution_name} 图片中...\n"
                                    )
                                cached_filename = (
                                    await self.file_cache.cache_base64_image(
                                        encoded_image, resolution_name
                                    )
                                )
                                local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                                response_state["url"] = local_url
                                response_state["generated_assets"]["upscaled_image"][
                                    "local_url"
                                ] = local_url
                                response_state["generated_assets"]["upscaled_image"][
                                    "url"
                                ] = local_url
                                self._mark_generation_succeeded(generation_result)
                                if stream:
                                    yield self._create_stream_chunk(
                                        f"✅ {resolution_name} 图片缓存成功\n"
                                    )
                                    yield self._create_stream_chunk(
                                        f"![Generated Image]({local_url})",
                                        finish_reason="stop",
                                    )
                                else:
                                    yield self._create_completion_response(
                                        local_url, media_type="image"
                                    )
                                if image_trace is not None:
                                    image_trace["upsample_ms"] = int(
                                        (time.time() - upsample_started_at) * 1000
                                    )
                                return
                            except Exception as e:
                                debug_logger.log_error(
                                    f"Failed to cache {resolution_name} image: {str(e)}"
                                )
                                response_state["url"] = image_url
                                response_state["generated_assets"]["upscaled_image"][
                                    "local_url"
                                ] = None
                                response_state["generated_assets"]["upscaled_image"][
                                    "url"
                                ] = image_url
                                response_state["generated_assets"]["upscaled_image"][
                                    "delivery_mode"
                                ] = "inline_base64_fallback"
                                self._mark_generation_succeeded(generation_result)
                                base64_url = f"data:image/jpeg;base64,{encoded_image}"
                                if stream:
                                    cache_error = self._normalize_error_message(
                                        e, max_length=120
                                    )
                                    yield self._create_stream_chunk(
                                        f"⚠️ 缓存失败: {cache_error}，返回内联图片...\n"
                                    )
                                    yield self._create_stream_chunk(
                                        f"![Generated Image]({base64_url})",
                                        finish_reason="stop",
                                    )
                                else:
                                    yield self._create_completion_response(
                                        base64_url, media_type="image"
                                    )
                                if image_trace is not None:
                                    image_trace["upsample_ms"] = int(
                                        (time.time() - upsample_started_at) * 1000
                                    )
                                return
                        else:
                            debug_logger.log_warning("[UPSAMPLE] 返回结果为空")
                            if stream:
                                yield self._create_stream_chunk(
                                    f"⚠️ 放大失败，返回原图...\n"
                                )
                            break  # 空结果不重试

                    except Exception as e:
                        error_str = str(e)
                        debug_logger.log_error(
                            f"[UPSAMPLE] 放大失败 (尝试 {retry_attempt + 1}/{max_retries}): {error_str}"
                        )
                        
                        # 检查是否是可重试错误（403、reCAPTCHA、超时等）
                        retry_reason = self.flow_client._get_retry_reason(error_str)
                        if retry_reason and retry_attempt < max_retries - 1:
                            if stream:
                                yield self._create_stream_chunk(
                                    f"⚠️ 放大遇到{retry_reason}，正在重试 ({retry_attempt + 2}/{max_retries})...\n"
                                )
                            # 等待一小段时间后重试
                            await asyncio.sleep(1)
                            continue
                        else:
                            if stream:
                                yield self._create_stream_chunk(
                                    f"⚠️ 放大失败: {error_str}，返回原图...\n"
                                )
                            break
                if image_trace is not None:
                    image_trace["upsample_ms"] = int(
                        (time.time() - upsample_started_at) * 1000
                    )
                # 放大失败回退原图时记录失败标记，便于调用方感知实际交付分辨率
                if upsample_resolution and media_id:
                    response_state.setdefault("generated_assets", {})[
                        "upscaled_image"
                    ] = {
                        "resolution": resolution_name,
                        "failed": True,
                        "delivery_mode": "origin_fallback",
                    }

            final_urls: List[str] = list(origin_urls)
            cache_started_at = time.time()
            if config.cache_enabled:
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text="caching_image",
                    progress=90,
                )
                if stream:
                    yield self._create_stream_chunk(
                        f"正在缓存 {len(origin_urls)} 张图片文件...\n"
                        if len(origin_urls) > 1
                        else "正在缓存 1K 图片文件...\n"
                    )
                cached_urls: List[str] = []
                cache_failed_err: Optional[Exception] = None
                for idx_img, origin_url in enumerate(origin_urls, start=1):
                    try:
                        cached_filename = await self.file_cache.download_and_cache(
                            origin_url, "image"
                        )
                        cached_urls.append(
                            f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                        )
                    except Exception as e:
                        debug_logger.log_error(
                            f"Failed to cache image #{idx_img}: {str(e)}"
                        )
                        cache_failed_err = e
                        cached_urls.append(origin_url)
                final_urls = cached_urls
                if stream:
                    if cache_failed_err is None:
                        yield self._create_stream_chunk(
                            "✅ 图片缓存成功,准备返回缓存地址...\n"
                            if len(origin_urls) > 1
                            else "✅ 1K 图片缓存成功,准备返回缓存地址...\n"
                        )
                    else:
                        cache_error = self._normalize_error_message(
                            cache_failed_err, max_length=120
                        )
                        yield self._create_stream_chunk(
                            f"⚠️ 缓存失败: {cache_error}\n正在返回源链接...\n"
                        )
            elif stream:
                yield self._create_stream_chunk("缓存已关闭,正在返回官方图片链接...\n")
            if image_trace is not None:
                image_trace["cache_image_ms"] = int(
                    (time.time() - cache_started_at) * 1000
                )

            # 返回结果
            # 存储URL用于日志记录
            local_url = final_urls[0]
            response_state["url"] = local_url
            if len(final_urls) > 1:
                response_state["urls"] = final_urls
            final_assets = {
                "type": "image",
                "origin_image_url": image_url,
                "final_image_url": local_url,
            }
            if len(final_urls) > 1:
                final_assets["origin_image_urls"] = origin_urls
                final_assets["final_image_urls"] = final_urls
            if native_2k_used:
                final_assets["native_2k"] = True
            # 保留放大失败回退标记（如有），便于调用方感知实际交付分辨率
            upscaled_marker = (response_state.get("generated_assets") or {}).get(
                "upscaled_image"
            )
            if upscaled_marker:
                final_assets["upscaled_image"] = upscaled_marker
            response_state["generated_assets"] = final_assets
            self._mark_generation_succeeded(generation_result)

            if stream:
                markdown_output = "\n\n".join(
                    f"![Generated Image]({u})" for u in final_urls
                )
                yield self._create_stream_chunk(
                    markdown_output, finish_reason="stop"
                )
            else:
                yield self._create_completion_response(
                    final_urls if len(final_urls) > 1 else local_url,
                    media_type="image",
                )

        finally:
            pass

    async def _handle_svg_generation(
        self,
        token,
        project_id: str,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        aspect_ratio: Optional[str] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        source_media_id: Optional[str] = None
        reference_media_ids: List[str] = []
        aspect_for_upload = aspect_ratio or "IMAGE_ASPECT_RATIO_LANDSCAPE"
        for idx, image_bytes in enumerate(images or []):
            media_id = await self.flow_client.upload_image(
                token.at,
                image_bytes,
                aspect_for_upload,
                project_id=project_id,
                token_id=token.id,
                google_cookies=getattr(token, "google_cookies", None),
            )
            if idx == 0:
                source_media_id = media_id
            else:
                reference_media_ids.append(media_id)

        svg_result = await self.flow_client.generate_svg_layers(
            token.at,
            project_id,
            prompt,
            aspect_ratio=aspect_ratio,
            source_media_id=source_media_id,
            reference_media_ids=reference_media_ids or None,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        svg_markup = svg_result.get("svg") or ""
        if svg_markup:
            svg_b64 = base64.b64encode(svg_markup.encode("utf-8")).decode("ascii")
            payload_uri = f"data:image/svg+xml;base64,{svg_b64}"
            media_type = "image"
            formatted_stream = f"![Generated Image]({payload_uri})"
        else:
            payload_uri = json.dumps(svg_result, ensure_ascii=False)
            media_type = "text"
            formatted_stream = payload_uri

        response_state["generated_assets"] = {
            "type": "svg",
            "media_id": svg_result.get("mediaId"),
            "layers": svg_result.get("layers") or [],
        }
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(formatted_stream, finish_reason="stop")
        else:
            yield self._create_completion_response(payload_uri, media_type=media_type)

    async def _handle_layers_generation(
        self,
        token,
        project_id: str,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        if not images:
            yield self._generation_error_response(
                generation_result, "图像拆图层需要至少提供 1 张输入图片", 400
            )
            return

        media_id = await self.flow_client.upload_image(
            token.at,
            images[0],
            "IMAGE_ASPECT_RATIO_LANDSCAPE",
            project_id=project_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        layers_result = await self.flow_client.decompose_image_layers(
            token.at,
            project_id,
            media_id,
            prompt=prompt or None,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        output_text = json.dumps(layers_result, ensure_ascii=False)
        response_state["generated_assets"] = {"type": "layers", **layers_result}
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(output_text, finish_reason="stop")
        else:
            yield self._create_completion_response(output_text, media_type="text")

    async def _handle_segments_generation(
        self,
        token,
        project_id: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        if not images:
            yield self._generation_error_response(
                generation_result, "对象分割需要至少提供 1 张输入图片", 400
            )
            return

        media_id = await self.flow_client.upload_image(
            token.at,
            images[0],
            "IMAGE_ASPECT_RATIO_LANDSCAPE",
            project_id=project_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        segments_result = await self.flow_client.segment_image(
            token.at,
            project_id,
            media_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        output_text = json.dumps(segments_result, ensure_ascii=False)
        response_state["generated_assets"] = {"type": "segments", **segments_result}
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(output_text, finish_reason="stop")
        else:
            yield self._create_completion_response(output_text, media_type="text")

    async def _handle_video_generation(
        self,
        token,
        project_id: str,
        model_config: dict,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        perf_trace: Optional[Dict[str, Any]] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        pending_token_state: Optional[Dict[str, bool]] = None,
        video_media_id: Optional[str] = None,
        source_videos: Optional[List[bytes]] = None,
        is_quota_probe: bool = False,
    ) -> AsyncGenerator:
        """处理视频生成 (异步轮询)"""

        if response_state is None:
            response_state = self._create_response_state()

        video_trace: Optional[Dict[str, Any]] = None
        if isinstance(perf_trace, dict):
            video_trace = perf_trace.setdefault("video_generation", {})
            video_trace["input_image_count"] = len(images) if images else 0

        # 不在本地等待视频硬并发槽位；请求一到就直接向上游提交。
        normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)

        if video_trace is not None:
            video_trace["slot_wait_ms"] = 0

        await self._update_request_log_progress(
            request_log_state,
            token_id=token.id,
            status_text="preparing_video",
            progress=24,
        )

        try:
            # 获取模型类型和配置
            video_type = model_config.get("video_type")
            supports_images = model_config.get("supports_images", False)
            min_images = model_config.get("min_images", 0)
            max_images = model_config.get("max_images", 0)
            use_v2_model_config = bool(model_config.get("use_v2_model_config", False))

            # 根据账号tier自动调整模型 key
            user_tier = normalized_tier

            original_model_key = model_config["model_key"]
            model_key, tier_message = self._resolve_video_model_key_for_tier(
                model_config, user_tier
            )
            if tier_message:
                if stream:
                    yield self._create_stream_chunk(f"{tier_message}\n")
                debug_logger.log_info(
                    f"[VIDEO] 账号层级模型调整: {original_model_key} -> {model_key}"
                )
            elif user_tier == "PAYGATE_TIER_TWO" and original_model_key == model_key:
                debug_logger.log_info(
                    f"[VIDEO] TIER_TWO 账号，未找到有效 ultra 变体，保持模型: {model_key}"
                )

            # 更新 model_config 中的 model_key
            model_config = dict(model_config)  # 创建副本避免修改原配置
            model_config["model_key"] = model_key

            # 图片数量
            image_count = len(images) if images else 0

            # 源视频 (Omni video edit) 校验
            source_video_count = len(source_videos) if source_videos else 0
            if video_trace is not None:
                video_trace["input_video_count"] = source_video_count
            source_video_error = source_video_validation_error(model_config, source_video_count)
            if source_video_error:
                if stream:
                    yield self._create_stream_chunk(f"{source_video_error}\n")
                yield self._generation_error_response(
                    generation_result, source_video_error, 400
                )
                return

            # ========== 验证和处理图片 ==========

            # T2V: 文生视频 - 不支持图片
            if video_type == "t2v":
                if image_count > 0:
                    if stream:
                        yield self._create_stream_chunk(
                            "⚠️ 文生视频模型不支持上传图片,将忽略图片仅使用文本提示词生成\n"
                        )
                    debug_logger.log_warning(
                        f"[T2V] 模型 {model_config['model_key']} 不支持图片,已忽略 {image_count} 张图片"
                    )
                images = None  # 清空图片
                image_count = 0

            # Omni: 无图走 T2V，有图走当前上游 Reference Images 直连链路
            elif video_type == "omni":
                if max_images is not None and image_count > max_images:
                    error_msg = f"Omni 模型最多支持 {max_images} 张参考图，当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    yield self._generation_error_response(generation_result, error_msg, 400)
                    return

            # I2V: 首尾帧模型 - 需要1-2张图片
            elif video_type == "i2v":
                if image_count < min_images or image_count > max_images:
                    error_msg = f"首尾帧模型需要 {min_images}-{max_images} 张图片，当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    yield self._generation_error_response(generation_result, error_msg, 400)
                    return

            # R2V: 多图生成 - 当前上游协议最多 3 张参考图
            elif video_type == "r2v":
                if max_images is not None and image_count > max_images:
                    error_msg = f"多图视频模型最多支持 {max_images} 张参考图，当前提供了 {image_count} 张"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    yield self._generation_error_response(generation_result, error_msg, 400)
                    return

            # ========== 上传图片 ==========
            start_media_id = None
            end_media_id = None
            reference_images = []
            uploaded_video_images: List[bytes] = []

            if (video_type == "omni" and source_videos) or (
                video_type in {"i2v", "r2v", "omni"} and images
            ):
                self._raise_if_token_quota_exhausted_before_upload(
                    token,
                    "video",
                    model=(
                        (
                            perf_trace.get("model")
                            if isinstance(perf_trace, dict)
                            else None
                        )
                        or model_config.get("model_key")
                    ),
                    is_quota_probe=is_quota_probe,
                )

            # Omni video edit: 先上传源视频，参考图随后按 Omni 参考图流程上传
            source_video: Optional[Dict[str, Any]] = None
            if video_type == "omni" and source_videos:
                if stream:
                    yield self._create_stream_chunk("上传 Omni 源视频...\n")
                source_video = await self.flow_client.upload_video(
                    token.at,
                    source_videos[0],
                    project_id=project_id,
                    token_id=token.id,
                    google_cookies=getattr(token, "google_cookies", None),
                )
                debug_logger.log_info(
                    f"[VIDEO OMNI-EDIT] 源视频已上传: {source_video['mediaId']} "
                    f"({source_video['durationSeconds']:.2f}s)"
                )

            async def _prepare_video_uploads(*, bypass_cache: bool = False) -> int:
                nonlocal start_media_id, end_media_id, reference_images, uploaded_video_images
                start_media_id = None
                end_media_id = None
                reference_images = []
                uploaded_video_images = []
                hits = 0

                # I2V: 首尾帧处理
                if video_type == "i2v" and images:
                    if image_count == 1:
                        uploaded_video_images = [images[0]]
                        media_ids, hits, _ = await self._upload_images_parallel(
                            token=token,
                            project_id=project_id,
                            images=uploaded_video_images,
                            aspect_ratio=model_config["aspect_ratio"],
                            bypass_cache=bypass_cache,
                        )
                        start_media_id = media_ids[0]
                        debug_logger.log_info(f"[I2V] 仅上传首帧: {start_media_id}")
                    elif image_count == 2:
                        uploaded_video_images = list(images[:2])
                        media_ids, hits, _ = await self._upload_images_parallel(
                            token=token,
                            project_id=project_id,
                            images=uploaded_video_images,
                            aspect_ratio=model_config["aspect_ratio"],
                            bypass_cache=bypass_cache,
                        )
                        start_media_id, end_media_id = media_ids[0], media_ids[1]
                        debug_logger.log_info(
                            f"[I2V] 上传首尾帧: {start_media_id}, {end_media_id}"
                        )

                # R2V: 多图处理
                elif video_type == "r2v" and images:
                    uploaded_video_images = list(images)
                    media_ids, hits, _ = await self._upload_images_parallel(
                        token=token,
                        project_id=project_id,
                        images=uploaded_video_images,
                        aspect_ratio=model_config["aspect_ratio"],
                        bypass_cache=bypass_cache,
                    )
                    reference_images = [
                        {
                            "imageUsageType": "IMAGE_USAGE_TYPE_ASSET",
                            "mediaId": media_id,
                        }
                        for media_id in media_ids
                    ]
                    debug_logger.log_info(
                        f"[R2V] 上传了 {len(reference_images)} 张参考图片"
                    )

                # Omni R2V / Edit: 参考图上传到 project，随后走当前参考图/编辑视频 RPC
                elif video_type == "omni" and images:
                    uploaded_video_images = list(images)
                    media_ids, hits, _ = await self._upload_images_parallel(
                        token=token,
                        project_id=project_id,
                        images=uploaded_video_images,
                        aspect_ratio=model_config["aspect_ratio"],
                        bypass_cache=bypass_cache,
                    )
                    reference_images = [
                        {
                            "imageUsageType": "IMAGE_USAGE_TYPE_ASSET",
                            "mediaId": media_id,
                        }
                        for media_id in media_ids
                    ]
                    debug_logger.log_info(
                        f"[VIDEO OMNI-R2V] 上传了 {len(reference_images)} 张参考图片"
                    )
                return hits

            if video_type == "i2v" and images and stream:
                if image_count == 1:
                    yield self._create_stream_chunk("上传首帧图片...\n")
                elif image_count == 2:
                    yield self._create_stream_chunk("上传首帧和尾帧图片...\n")
            elif video_type == "r2v" and images and stream:
                yield self._create_stream_chunk(f"上传 {image_count} 张参考图片...\n")
            elif video_type == "omni" and images and stream:
                yield self._create_stream_chunk(
                    f"上传 {image_count} 张 Omni 参考图片...\n"
                )

            video_upload_cache_hits = await _prepare_video_uploads(bypass_cache=False)

            # ========== 调用生成API ==========
            if stream:
                yield self._create_stream_chunk("提交视频生成任务...\n")
            submit_started_at = time.time()

            async def _submit_video_with_images():
                # I2V: 首尾帧生成
                if video_type == "i2v" and start_media_id:
                    if end_media_id:
                        return await self.flow_client.generate_video_start_end(
                            at=token.at,
                            project_id=project_id,
                            prompt=prompt,
                            model_key=model_config["model_key"],
                            aspect_ratio=model_config["aspect_ratio"],
                            start_media_id=start_media_id,
                            end_media_id=end_media_id,
                            use_v2_model_config=use_v2_model_config,
                            user_paygate_tier=normalized_tier,
                            token_id=token.id,
                            token_video_concurrency=token.video_concurrency,
                            google_cookies=getattr(token, "google_cookies", None),
                        )
                    # 只有首帧 - 需要去掉 model_key 中的 _fl
                    # 情况1: _fl_ 在中间 (如 veo_3_1_i2v_s_fast_fl_ultra_relaxed -> veo_3_1_i2v_s_fast_ultra_relaxed)
                    # 情况2: _fl 在结尾 (如 veo_3_1_i2v_s_fast_ultra_fl -> veo_3_1_i2v_s_fast_ultra)
                    actual_model_key = model_config["model_key"].replace("_fl_", "_")
                    if actual_model_key.endswith("_fl"):
                        actual_model_key = actual_model_key[:-3]
                    debug_logger.log_info(
                        f"[I2V] 单帧模式，model_key: {model_config['model_key']} -> {actual_model_key}"
                    )
                    return await self.flow_client.generate_video_start_image(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=actual_model_key,
                        aspect_ratio=model_config["aspect_ratio"],
                        start_media_id=start_media_id,
                        use_v2_model_config=use_v2_model_config,
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                        google_cookies=getattr(token, "google_cookies", None),
                    )

                # R2V: 多图生成
                if video_type == "r2v" and reference_images:
                    return await self.flow_client.generate_video_reference_images(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=model_config["model_key"],
                        aspect_ratio=model_config["aspect_ratio"],
                        reference_images=reference_images,
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                        google_cookies=getattr(token, "google_cookies", None),
                    )

                # Omni video edit: 源视频 + 可选参考图 (jIps6 / macaron_cookie_edit)
                if video_type == "omni" and source_video:
                    return await self.flow_client.generate_video_edit(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=model_config.get(
                            "edit_model_key", "macaron_cookie_edit"
                        ),
                        aspect_ratio=model_config["aspect_ratio"],
                        video_media_id=source_video["mediaId"],
                        video_duration_seconds=source_video["durationSeconds"],
                        reference_media_ids=[ref["mediaId"] for ref in reference_images],
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                        google_cookies=getattr(token, "google_cookies", None),
                    )

                # Omni: 有图走 Reference Images 直连链路
                if video_type == "omni" and reference_images:
                    return await self.flow_client.generate_video_reference_images(
                        at=token.at,
                        project_id=project_id,
                        prompt=prompt,
                        model_key=model_config.get(
                            "reference_model_key", "macaron_cookie_r2v_8s"
                        ),
                        aspect_ratio=model_config["aspect_ratio"],
                        reference_images=reference_images,
                        user_paygate_tier=normalized_tier,
                        token_id=token.id,
                        token_video_concurrency=token.video_concurrency,
                        google_cookies=getattr(token, "google_cookies", None),
                    )
                return None

            if (
                (video_type == "i2v" and start_media_id)
                or (video_type == "r2v" and reference_images)
                or (video_type == "omni" and (source_video or reference_images))
            ):
                if video_type == "omni" and source_video and stream:
                    yield self._create_stream_chunk("提交 Omni 视频编辑任务...\n")
                elif video_type == "omni" and reference_images and stream:
                    yield self._create_stream_chunk("提交 Omni 参考图视频任务...\n")
                try:
                    result = await _submit_video_with_images()
                except Exception as video_err:
                    # An edit may report the source video itself as missing.
                    # Re-uploading the reference images cannot repair that error.
                    if (
                        source_video is None
                        and uploaded_video_images
                        and video_upload_cache_hits > 0
                        and _is_stale_uploaded_media_error(video_err)
                    ):
                        debug_logger.log_warning(
                            "[UPLOAD_CACHE] 视频参考图已失效，清理缓存并重新上传一次"
                        )
                        await self._invalidate_uploaded_images(
                            token, project_id, uploaded_video_images
                        )
                        await _prepare_video_uploads(bypass_cache=True)
                        result = await _submit_video_with_images()
                    else:
                        raise

            # Extend: 视频续写
            elif video_type == "extend":
                if not video_media_id:
                    error_msg = "视频续写需要提供源视频的 mediaGenerationId，请在 image_url 中传入 extend://VIDEO_MEDIA_ID"
                    if stream:
                        yield self._create_stream_chunk(f"{error_msg}\n")
                    yield self._generation_error_response(generation_result, error_msg, 400)
                    return

                debug_logger.log_info(f"[EXTEND] 续写视频: {video_media_id}")
                if stream:
                    yield self._create_stream_chunk(
                        f"视频续写任务提交中，源视频: {video_media_id[:8]}...\n"
                    )
                result = await self.flow_client.generate_video_extend(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    video_media_id=video_media_id,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                )

            # T2V 或 R2V无图: 纯文本生成
            else:
                result = await self.flow_client.generate_video_text(
                    at=token.at,
                    project_id=project_id,
                    prompt=prompt,
                    model_key=model_config["model_key"],
                    aspect_ratio=model_config["aspect_ratio"],
                    use_v2_model_config=use_v2_model_config,
                    user_paygate_tier=normalized_tier,
                    token_id=token.id,
                    token_video_concurrency=token.video_concurrency,
                    google_cookies=getattr(token, "google_cookies", None),
                )
            if video_trace is not None:
                video_trace["submit_generation_ms"] = int(
                    (time.time() - submit_started_at) * 1000
                )

            direct_video_url = str(result.get("video_url") or "").strip()
            if result.get("direct_media") and direct_video_url:
                direct_media_id = (
                    str(result.get("media_id") or "").strip()
                    or str(result.get("mediaGenerationId") or "").strip()
                    or self._extract_video_media_id_from_url(direct_video_url)
                )
                if direct_media_id:
                    await self._record_video_media_origin(
                        direct_media_id,
                        getattr(token, "id", None),
                        project_id,
                    )
                await self.token_manager.record_usage(token.id, is_video=True)
                await self.token_manager.record_success(token.id)
                if getattr(self, "load_balancer", None):
                    video_model = (
                        perf_trace.get("model")
                        if isinstance(perf_trace, dict)
                        else None
                    ) or model_config.get("model_key")
                    if hasattr(self.load_balancer, "clear_token_quota_exhausted"):
                        self.load_balancer.clear_token_quota_exhausted(
                            token.id, "video", model=video_model
                        )
                    elif hasattr(self.load_balancer, "clear_quota_cooldown"):
                        self.load_balancer.clear_quota_cooldown(token.id, "video")
                if self.proxy_manager and hasattr(
                    self.proxy_manager,
                    "record_attempt_success",
                ):
                    fingerprint = self.flow_client.get_request_fingerprint() or {}
                    await self.proxy_manager.record_attempt_success(
                        token.id,
                        str(fingerprint.get("proxy_url") or "").strip(),
                    )

                duration = time.time() - submit_started_at
                response_state["url"] = direct_video_url
                response_state["generated_assets"] = {
                    "type": "video",
                    "final_video_url": direct_video_url,
                    "delivery_mode": "frontend_direct_media",
                }
                await self._update_request_log_progress(
                    request_log_state,
                    token_id=token.id,
                    status_text="completed",
                    progress=100,
                )
                prompt_for_log = (
                    prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)"
                )
                await self._log_request(
                    token.id,
                    "generate_video",
                    {
                        "model": model_key,
                        "prompt": prompt_for_log,
                        "delivery_mode": "frontend_direct_media",
                    },
                    {
                        "status": "success",
                        "model": model_key,
                        "prompt": prompt_for_log,
                        "url": direct_video_url,
                        "performance": {
                            "status": "success",
                            "total_ms": int(duration * 1000),
                        },
                    },
                    200,
                    duration,
                    log_id=request_log_state.get("id"),
                    status_text="completed",
                    progress=100,
                )
                self._mark_generation_succeeded(generation_result)
                if stream:
                    yield self._create_stream_chunk(
                        f"<video src='{direct_video_url}' controls style='max-width:100%'></video>",
                        finish_reason="stop",
                    )
                else:
                    yield self._create_completion_response(
                        direct_video_url,
                        media_type="video",
                    )
                return

            # 获取task_id和operations
            operations = result.get("operations", [])
            if not operations:
                yield self._generation_error_response(
                    generation_result, "生成任务创建失败", 502
                )
                return

            operation = operations[0]
            task_id = operation["operation"]["name"]
            scene_id = operation.get("sceneId")

            # 保存Task到数据库
            task = Task(
                task_id=task_id,
                token_id=token.id,
                model=model_config["model_key"],
                prompt=prompt,
                status="processing",
                scene_id=scene_id,
            )
            await self.db.create_task(task)
            await self._update_request_log_progress(
                request_log_state,
                token_id=token.id,
                status_text="video_submitted",
                progress=45,
                response_extra={"task_id": task_id, "scene_id": scene_id},
            )

            # 轮询结果
            if stream:
                yield self._create_stream_chunk(f"视频生成中...\n")

            # 检查是否需要放大
            upsample_config = model_config.get("upsample")

            # 如果是 extend，传入源视频 media_id 用于后续拼接
            extend_source_id = video_media_id if video_type == "extend" else None
            async for chunk in self._poll_video_result(
                token,
                project_id,
                operations,
                stream,
                upsample_config,
                generation_result,
                response_state,
                request_log_state,
                extend_source_media_id=extend_source_id,
            ):
                yield chunk

        finally:
            pass

    async def _handle_svg_generation(
        self,
        token,
        project_id: str,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        aspect_ratio: Optional[str] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        source_media_id: Optional[str] = None
        reference_media_ids: List[str] = []
        aspect_for_upload = aspect_ratio or "IMAGE_ASPECT_RATIO_LANDSCAPE"
        for idx, image_bytes in enumerate(images or []):
            media_id = await self.flow_client.upload_image(
                token.at,
                image_bytes,
                aspect_for_upload,
                project_id=project_id,
                token_id=token.id,
                google_cookies=getattr(token, "google_cookies", None),
            )
            if idx == 0:
                source_media_id = media_id
            else:
                reference_media_ids.append(media_id)

        svg_result = await self.flow_client.generate_svg_layers(
            token.at,
            project_id,
            prompt,
            aspect_ratio=aspect_ratio,
            source_media_id=source_media_id,
            reference_media_ids=reference_media_ids or None,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        svg_markup = svg_result.get("svg") or ""
        if svg_markup:
            svg_b64 = base64.b64encode(svg_markup.encode("utf-8")).decode("ascii")
            payload_uri = f"data:image/svg+xml;base64,{svg_b64}"
            media_type = "image"
            formatted_stream = f"![Generated Image]({payload_uri})"
        else:
            payload_uri = json.dumps(svg_result, ensure_ascii=False)
            media_type = "text"
            formatted_stream = payload_uri

        response_state["generated_assets"] = {
            "type": "svg",
            "media_id": svg_result.get("mediaId"),
            "layers": svg_result.get("layers") or [],
        }
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(formatted_stream, finish_reason="stop")
        else:
            yield self._create_completion_response(payload_uri, media_type=media_type)

    async def _handle_layers_generation(
        self,
        token,
        project_id: str,
        prompt: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        if not images:
            yield self._generation_error_response(
                generation_result, "图像拆图层需要至少提供 1 张输入图片", 400
            )
            return

        media_id = await self.flow_client.upload_image(
            token.at,
            images[0],
            "IMAGE_ASPECT_RATIO_LANDSCAPE",
            project_id=project_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        layers_result = await self.flow_client.decompose_image_layers(
            token.at,
            project_id,
            media_id,
            prompt=prompt or None,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        output_text = json.dumps(layers_result, ensure_ascii=False)
        response_state["generated_assets"] = {"type": "layers", **layers_result}
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(output_text, finish_reason="stop")
        else:
            yield self._create_completion_response(output_text, media_type="text")

    async def _handle_segments_generation(
        self,
        token,
        project_id: str,
        images: Optional[List[bytes]],
        stream: bool,
        *,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator:
        if response_state is None:
            response_state = self._create_response_state()

        if not images:
            yield self._generation_error_response(
                generation_result, "对象分割需要至少提供 1 张输入图片", 400
            )
            return

        media_id = await self.flow_client.upload_image(
            token.at,
            images[0],
            "IMAGE_ASPECT_RATIO_LANDSCAPE",
            project_id=project_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        segments_result = await self.flow_client.segment_image(
            token.at,
            project_id,
            media_id,
            token_id=token.id,
            google_cookies=getattr(token, "google_cookies", None),
        )
        output_text = json.dumps(segments_result, ensure_ascii=False)
        response_state["generated_assets"] = {"type": "segments", **segments_result}
        self._mark_generation_succeeded(generation_result)
        if stream:
            yield self._create_stream_chunk(output_text, finish_reason="stop")
        else:
            yield self._create_completion_response(output_text, media_type="text")

    async def _poll_video_result(
        self,
        token,
        project_id: str,
        operations: List[Dict],
        stream: bool,
        upsample_config: Optional[Dict] = None,
        generation_result: Optional[Dict[str, Any]] = None,
        response_state: Optional[Dict[str, Any]] = None,
        request_log_state: Optional[Dict[str, Any]] = None,
        extend_source_media_id: Optional[str] = None,
    ) -> AsyncGenerator:
        """轮询视频生成结果
        
        Args:
            upsample_config: 放大配置 {"resolution": "VIDEO_RESOLUTION_4K", "model_key": "veo_3_1_upsampler_4k"}
        """

        if response_state is None:
            response_state = self._create_response_state()

        normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)
        poll_interval = max(0.1, float(config.poll_interval))
        max_attempts = _video_poll_attempt_budget(
            config.video_timeout,
            poll_interval,
            upsample=bool(upsample_config),
        )
        poll_budget_seconds = max_attempts * poll_interval
        poll_deadline = time.monotonic() + poll_budget_seconds

        consecutive_poll_errors = 0
        last_poll_error: Optional[Exception] = None
        max_consecutive_poll_errors = 3

        for attempt in range(max_attempts):
            remaining = poll_deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval, remaining))
            remaining = poll_deadline - time.monotonic()
            if remaining <= 0:
                break

            try:
                # Include the status RPC itself in the wall-time budget. The outer
                # deadline prevents slow retries from extending video_timeout.
                result = await asyncio.wait_for(
                    self.flow_client.check_video_status(
                        token.at,
                        operations,
                        token_id=token.id,
                        google_cookies=getattr(token, "google_cookies", None),
                    ),
                    timeout=remaining,
                )
                checked_operations = result.get("operations", [])
                consecutive_poll_errors = 0
                last_poll_error = None

                if not checked_operations:
                    continue

                operation = checked_operations[0]
                status = operation.get("status")

                # 状态更新 - 每20秒报告一次 (poll_interval=3秒, 20秒约7次轮询)
                progress_update_interval = 7  # 每7次轮询 = 21秒
                if stream and attempt % progress_update_interval == 0:  # 每20秒报告一次
                    progress = min(int((attempt / max_attempts) * 100), 95)
                    await self._update_request_log_progress(
                        request_log_state,
                        token_id=token.id,
                        status_text="video_polling",
                        progress=max(45, progress),
                        response_extra={"upstream_status": status},
                    )
                    yield self._create_stream_chunk(f"生成进度: {progress}%\n")

                # 检查状态
                if status == "MEDIA_GENERATION_STATUS_SUCCESSFUL":
                    try:
                        resolved_video = await self._resolve_video_asset(
                            token, operation
                        )
                    except Exception as redirect_error:
                        media_name = (
                            operation.get("mediaName")
                            or operation.get("name")
                            or operation["operation"].get("name")
                        )
                        error_msg = f"视频生成成功但获取媒体地址失败: {self._normalize_error_message(redirect_error)}"
                        debug_logger.log_warning(
                            f"[VIDEO POLL] 获取视频URL失败: media={media_name}, error={redirect_error}"
                        )
                        await self._fail_video_task(checked_operations, error_msg)
                        yield self._generation_error_response(generation_result, error_msg, 502)
                        return

                    video_url = resolved_video["video_url"]
                    video_media_id = resolved_video["video_media_id"]
                    aspect_ratio = resolved_video["aspect_ratio"]
                    media_name = resolved_video["media_name"]
                    metadata = resolved_video["metadata"]
                    video_info = resolved_video["video_info"]

                    if video_media_id:
                        await self._record_video_media_origin(
                            video_media_id,
                            getattr(token, "id", None),
                            project_id,
                        )

                    media_fetch_error = None
                    if not video_url:
                        media_name_for_fetch = operation.get("mediaName") or operation[
                            "operation"
                        ].get("name", "")
                        if media_name_for_fetch:
                            if stream:
                                yield self._create_stream_chunk(
                                    "视频生成完成，正在下载视频文件...\n"
                                )
                            try:
                                media_result = await self.flow_client.get_media(
                                    token.at,
                                    media_name_for_fetch,
                                    token_id=token.id,
                                    google_cookies=getattr(
                                        token, "google_cookies", None
                                    ),
                                    project_id=project_id,
                                )
                                encoded_video = media_result.get("video", {}).get(
                                    "encodedVideo", ""
                                )
                                if encoded_video:
                                    cached_filename = (
                                        await self.file_cache.cache_base64_video(
                                        encoded_video
                                    )
                                    )
                                    video_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                                    video_info["fifeUrl"] = video_url
                                    debug_logger.log_info(
                                        f"[VIDEO] Video fetched via get_media and cached: {cached_filename}"
                                    )
                                else:
                                    debug_logger.log_error(
                                        "[VIDEO] get_media returned empty encodedVideo"
                                    )
                            except Exception as fetch_err:
                                media_fetch_error = fetch_err
                                debug_logger.log_error(
                                    f"[VIDEO] Failed to fetch video via get_media: {fetch_err}"
                                )

                    if not video_url:
                        error_msg = "视频生成成功但未获取到媒体地址"
                        await self._fail_video_task(checked_operations, error_msg)
                        yield self._generation_error_response(
                            generation_result, error_msg, 502, cause=media_fetch_error
                        )
                        return

                    video_info["url"] = video_url
                    video_info["mediaName"] = media_name
                    video_info["mediaGenerationId"] = video_media_id
                    metadata.setdefault("video", video_info)
                    operation["operation"]["metadata"] = metadata

                    # ========== 视频放大处理 ==========
                    if upsample_config and video_media_id:
                        if stream:
                            resolution_name = (
                                "4K"
                                if "4K" in upsample_config["resolution"]
                                else "1080P"
                            )
                            yield self._create_stream_chunk(
                                f"\n视频生成完成，开始 {resolution_name} 放大处理...（可能需要 30 分钟）\n"
                            )
                        
                        try:
                            # 提交放大任务
                            upsample_result = await self.flow_client.upsample_video(
                                at=token.at,
                                project_id=project_id,
                                video_media_id=video_media_id,
                                aspect_ratio=aspect_ratio,
                                resolution=upsample_config["resolution"],
                                model_key=upsample_config["model_key"],
                                user_paygate_tier=normalized_tier,
                                token_id=token.id,
                                token_video_concurrency=token.video_concurrency,
                                google_cookies=getattr(token, "google_cookies", None),
                            )
                            
                            upsample_operations = upsample_result.get("operations", [])
                            if upsample_operations:
                                if stream:
                                    yield self._create_stream_chunk(
                                        "放大任务已提交，继续轮询...\n"
                                    )
                                
                                # 递归轮询放大结果（不再放大）
                                async for chunk in self._poll_video_result(
                                    token,
                                    project_id,
                                    upsample_operations,
                                    stream,
                                    None,
                                    generation_result,
                                    response_state,
                                    request_log_state,
                                ):
                                    yield chunk
                                return
                            else:
                                if stream:
                                    yield self._create_stream_chunk(
                                        "⚠️ 放大任务创建失败，返回原始视频\n"
                                    )
                        except Exception as e:
                            debug_logger.log_error(f"Video upsample failed: {str(e)}")
                            if stream:
                                yield self._create_stream_chunk(
                                    f"⚠️ 放大失败: {str(e)}，返回原始视频\n"
                            )
                            
                    # Current Flow returns the generated extend media as its own
                    # asset. There is no current frontend RPC that concatenates
                    # two media IDs, so never label this single segment as a
                    # completed 16-second composite.
                    if extend_source_media_id and video_media_id and stream:
                        yield self._create_stream_chunk(
                            "续写片段已生成；当前 Flow 前端未提供媒体拼接 RPC，返回续写片段。\n"
                        )

                    # 缓存视频 (如果启用)
                    local_url = video_url
                    if config.cache_enabled:
                        await self._update_request_log_progress(
                            request_log_state,
                            token_id=token.id,
                            status_text="caching_video",
                            progress=92,
                        )
                        try:
                            if stream:
                                yield self._create_stream_chunk("正在缓存视频文件...\n")
                            cached_filename = await self.file_cache.download_and_cache(
                                video_url, "video"
                            )
                            local_url = f"{self._get_base_url(response_state)}/tmp/{cached_filename}"
                            if stream:
                                yield self._create_stream_chunk(
                                    "✅ 视频缓存成功,准备返回缓存地址...\n"
                                )
                        except Exception as e:
                            debug_logger.log_error(f"Failed to cache video: {str(e)}")
                            # 缓存失败不影响结果返回,使用原始URL
                            local_url = video_url
                            if stream:
                                cache_error = self._normalize_error_message(
                                    e, max_length=120
                                )
                                yield self._create_stream_chunk(
                                    f"⚠️ 缓存失败: {cache_error}\n正在返回源链接...\n"
                                )
                    else:
                        if stream:
                            yield self._create_stream_chunk(
                                "缓存已关闭,正在返回源链接...\n"
                            )

                    # 更新数据库
                    task_id = operation["operation"]["name"]
                    await self.db.update_task(
                        task_id,
                        status="completed",
                        progress=100,
                        result_urls=[local_url],
                        completed_at=time.time(),
                    )

                    # 存储URL用于日志记录
                    response_state["url"] = local_url
                    response_state["generated_assets"] = {
                        "type": "video",
                        "final_video_url": local_url,
                        "mediaGenerationId": video_media_id,
                        "mediaName": media_name,
                        "aspectRatio": aspect_ratio,
                        "model": resolved_video.get("model"),
                        "duration": resolved_video.get("duration"),
                    }

                    # 返回结果
                    self._mark_generation_succeeded(generation_result)

                    if stream:
                        yield self._create_stream_chunk(
                            f"<video src='{local_url}' data-media-id='{video_media_id}' controls style='max-width:100%'></video>",
                            finish_reason="stop",
                        )

                    else:
                        yield self._create_completion_response(
                            local_url,  # 直接传URL,让方法内部格式化
                            media_type="video",
                        )
                    return

                elif status == "MEDIA_GENERATION_STATUS_FAILED":
                    # 生成失败 - 提取错误信息
                    error_info = (operation.get("operation") or {}).get("error") or {}
                    error_code = error_info.get("code", "unknown")
                    error_message = error_info.get("message", "未知错误")
                    
                    # 更新数据库任务状态
                    await self._fail_video_task(
                        checked_operations, f"{error_message} (code: {error_code})"
                    )
                    
                    is_content_policy = (
                        is_content_policy_error(error_code)
                        or is_content_policy_error(error_message)
                    )
                    if is_content_policy:
                        friendly_error = f"视频生成失败: {error_message}"
                        response_status = 400
                        response_error_code = "content_policy_violation"
                    else:
                        # 返回友好的错误消息，提示用户重试
                        friendly_error = f"视频生成失败: {error_message}，请重试"
                        response_status = 502
                        response_error_code = None
                    if stream:
                        yield self._create_stream_chunk(f"错误: {friendly_error}\n")
                    yield self._generation_error_response(
                        generation_result,
                        friendly_error,
                        response_status,
                        error_code=response_error_code,
                    )
                    return

                elif status.startswith("MEDIA_GENERATION_STATUS_ERROR"):
                    # ??????
                    error_msg = f"视频生成失败: {status}"
                    await self._fail_video_task(checked_operations, error_msg)
                    yield self._generation_error_response(generation_result, error_msg, 502)
                    return
                    
            except Exception as e:
                last_poll_error = e
                consecutive_poll_errors += 1
                debug_logger.log_error(f"Poll error: {str(e)}")
                if consecutive_poll_errors >= max_consecutive_poll_errors:
                    error_msg = f"视频状态查询失败: {self._normalize_error_message(e)}"
                    await self._fail_video_task(operations, error_msg)
                    if stream:
                        yield self._create_stream_chunk(f"错误: {error_msg}\n")
                    yield self._generation_error_response(
                        generation_result, error_msg, 502, cause=e
                    )
                    return
                continue

        # 超时
        if last_poll_error is not None:
            error_msg = f"视频状态查询持续失败: {self._normalize_error_message(last_poll_error)}"
        else:
            error_msg = f"视频生成超时 (超过 {int(poll_budget_seconds)} 秒仍未完成)"
        await self._fail_video_task(operations, error_msg)
        yield self._generation_error_response(
            generation_result, error_msg, 504, cause=last_poll_error
        )

    # ========== 响应格式化 ==========

    def _create_stream_chunk(
        self, content: str, role: str = None, finish_reason: str = None
    ) -> str:
        """创建流式响应chunk"""
        import json
        import time

        chunk = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "flow2api",
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        }

        if role:
            chunk["choices"][0]["delta"]["role"] = role

        if finish_reason:
            chunk["choices"][0]["delta"]["content"] = content
        else:
            chunk["choices"][0]["delta"]["reasoning_content"] = content

        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    def _create_completion_response(
        self,
        content: Any,
        media_type: str = "image",
        is_availability_check: bool = False,
    ) -> str:
        """创建非流式响应

        Args:
            content: 媒体URL(字符串或URL列表)或纯文本消息
            media_type: 媒体类型 ("image" 或 "video")
            is_availability_check: 是否为可用性检查响应 (纯文本消息)

        Returns:
            JSON格式的响应
        """
        import json
        import time

        extra_urls: Optional[List[str]] = None
        # 可用性检查或纯文本/JSON工具响应: 返回纯文本消息
        if is_availability_check or media_type == "text":
            formatted_content = str(content)
        elif isinstance(content, list):
            extra_urls = [str(u) for u in content if u]
            if media_type == "video":
                formatted_content = "\n\n".join(
                    f"```html\n<video src='{u}' controls></video>\n```"
                    for u in extra_urls
                )
            else:
                formatted_content = "\n\n".join(
                    f"![Generated Image]({u})" for u in extra_urls
                )
        else:
            # 媒体生成: 根据媒体类型格式化内容为Markdown
            if media_type == "video":
                formatted_content = (
                    f"```html\n<video src='{content}' controls></video>\n```"
                )
            else:  # image
                formatted_content = f"![Generated Image]({content})"

        response = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "flow2api",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": formatted_content},
                    "finish_reason": "stop",
                }
            ],
        }
        if extra_urls:
            response["urls"] = extra_urls

        return json.dumps(response, ensure_ascii=False)

    def _create_error_response(
        self,
        error_message: str,
        status_code: int = 500,
        *,
        error_code: Optional[str] = None,
    ) -> str:
        """创建错误响应"""
        import json

        error = {
            "error": {
                "message": error_message,
                "type": "server_error"
                if status_code >= 500
                else "invalid_request_error",
                "code": str(error_code or "generation_failed"),
                "status_code": status_code,
            }
        }

        return json.dumps(error, ensure_ascii=False)

    def _get_base_url(self, response_state: Optional[Dict[str, Any]] = None) -> str:
        """获取基础URL用于缓存文件访问"""
        # 已配置缓存访问域名时，始终优先使用它，避免被请求 Host/IP 覆盖。
        if config.cache_base_url:
            return config.cache_base_url.rstrip("/")

        request_base_url = ""
        if isinstance(response_state, dict):
            request_base_url = (
                (response_state.get("base_url") or "").strip().rstrip("/")
            )
        if request_base_url:
            return request_base_url

        # 回退到服务地址，避免把监听地址 0.0.0.0 / :: 直接返回给客户端
        server_host = (config.server_host or "").strip()
        if server_host in {"", "0.0.0.0", "::", "[::]"}:
            server_host = "127.0.0.1"

        return f"http://{server_host}:{config.server_port}"

    async def _update_request_log_progress(
        self,
        request_log_state: Optional[Dict[str, Any]],
        *,
        token_id: Optional[int] = None,
        status_text: str,
        progress: int,
        response_extra: Optional[Dict[str, Any]] = None,
    ):
        """?????????????"""
        if not isinstance(request_log_state, dict):
            return
        log_id = request_log_state.get("id")
        if not log_id:
            return

        safe_progress = max(0, min(100, int(progress)))
        now = time.time()
        last_status_text = str(request_log_state.get("last_status_text") or "").strip()
        last_progress = int(request_log_state.get("last_progress") or 0)
        last_updated_at = float(request_log_state.get("last_progress_update_at") or 0)

        request_log_state["progress"] = safe_progress
        request_log_state["last_status_text"] = status_text
        request_log_state["last_progress"] = safe_progress
        payload = {
            "status": "processing",
            "status_text": status_text,
            "progress": safe_progress,
        }
        if isinstance(response_extra, dict):
            payload.update(response_extra)

        should_write = (
            safe_progress in (0, 100)
            or status_text != last_status_text
            or safe_progress >= last_progress + 5
            or (now - last_updated_at) >= 1.0
        )
        if not should_write:
            return

        request_log_state["last_progress_update_at"] = now

        try:
            await self.db.update_request_log(
                log_id,
                token_id=token_id,
                response_body=json.dumps(payload, ensure_ascii=False),
                status_code=102,
                duration=0,
                status_text=status_text,
                progress=safe_progress,
            )
        except Exception as e:
            debug_logger.log_error(f"Failed to update request log progress: {e}")

    @staticmethod
    def _image_log_value(value: Any) -> Any:
        """Omit inline image bytes without mutating client data or shifting variant indices."""
        if isinstance(value, str) and value.startswith("data:image/"):
            return None
        if isinstance(value, list):
            return [GenerationHandler._image_log_value(item) for item in value]
        if isinstance(value, dict):
            return {key: GenerationHandler._image_log_value(item) for key, item in value.items()}
        return value

    async def _log_request(
        self,
        token_id: Optional[int],
        operation: str,
        request_data: Dict[str, Any],
        response_data: Dict[str, Any],
        status_code: int,
        duration: float,
        log_id: Optional[int] = None,
        status_text: Optional[str] = None,
        progress: Optional[int] = None,
    ):
        """???????????? log_id ????????"""
        try:
            effective_status_text = status_text or (
                "completed"
                if status_code == 200
                else "failed"
                if status_code >= 400
                else "processing"
            )
            effective_progress = progress
            if effective_progress is None:
                effective_progress = (
                    100 if status_code == 200 else 0 if status_code >= 400 else 0
                )
            effective_progress = max(0, min(100, int(effective_progress)))

            request_body = json.dumps(request_data, ensure_ascii=False)
            if operation == "generate_image":
                response_data = response_data.copy()
                for key in ("url", "generated_assets"):
                    if key in response_data:
                        response_data[key] = self._image_log_value(response_data[key])
            response_body = json.dumps(response_data, ensure_ascii=False)

            if log_id:
                await self.db.update_request_log(
                    log_id,
                    token_id=token_id,
                    operation=operation,
                    request_body=request_body,
                    response_body=response_body,
                    status_code=status_code,
                    duration=duration,
                    status_text=effective_status_text,
                    progress=effective_progress,
                )
                return log_id

            log = RequestLog(
                token_id=token_id,
                operation=operation,
                request_body=request_body,
                response_body=response_body,
                status_code=status_code,
                duration=duration,
                status_text=effective_status_text,
                progress=effective_progress,
            )
            return await self.db.add_request_log(log)
        except Exception as e:
            debug_logger.log_error(f"Failed to log request: {e}")
            return None
