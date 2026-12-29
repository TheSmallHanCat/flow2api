"""Load balancing module for Flow2API"""

import asyncio
import random
import time
import uuid
from typing import Any, Optional, Dict, Iterable
from ..core.models import Token
from ..core.config import config
from ..core.account_tiers import (
    get_paygate_tier_label,
    get_required_paygate_tier_for_model,
    normalize_user_paygate_tier,
    supports_model_for_tier,
)
from .concurrency_manager import ConcurrencyManager
from ..core.logger import debug_logger

# 配额耗尽 (PUBLIC_ERROR_USER_QUOTA_REACHED) 后降低该 token 优先级的最长时长；
# 期间余额回升（充值/额度刷新）会提前解除
QUOTA_COOLDOWN_SECONDS = 6 * 3600
# 单模型每日配额耗尽 (PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED) 后的默认冷却时长；
# 按 (token_id, scope:model_bucket) 隔离，不影响同账号下其他模型
PER_MODEL_QUOTA_COOLDOWN_SECONDS = 600
# 所有候选账号都处于配额冷却期时，允许单次探测恢复的最小间隔
QUOTA_PROBE_INTERVAL_SECONDS = 300
# 单次探测租约时长（避免并发请求同时探测同一个冷却账号）
QUOTA_PROBE_LEASE_SECONDS = 120
# 风控拒绝 (PUBLIC_ERROR_UNUSUAL_ACTIVITY) 后降低该 token 优先级的时长：
# 连续被拒按倍数递增 (5m -> 15m -> 45m -> 60m)，成功一次即重置
RISK_COOLDOWN_SECONDS = 300
RISK_COOLDOWN_MULTIPLIER = 3
RISK_COOLDOWN_MAX_SECONDS = 3600


class LoadBalancer:
    """Token load balancer with load-aware selection"""

    def __init__(
        self, token_manager, concurrency_manager: Optional[ConcurrencyManager] = None
    ):
        self.token_manager = token_manager
        self.concurrency_manager = concurrency_manager
        self._image_pending: Dict[int, int] = {}
        self._video_pending: Dict[int, int] = {}
        self._pending_lock = asyncio.Lock()
        self._round_robin_state: Dict[str, Optional[int]] = {
            "image": None,
            "video": None,
            "default": None,
        }
        self._rr_lock = asyncio.Lock()
        # (token_id, "image"/"video" or "image:<bucket>"/"video:<bucket>") -> monotonic expiry
        self._quota_cooldown: Dict[tuple[int, str], float] = {}
        # 配额耗尽时记录的余额；余额高于该值说明已充值，解除冷却
        self._quota_credits: Dict[tuple[int, str], int] = {}
        # 显式标记为配额耗尽的 key（区分于风控冷却）
        self._quota_exhausted: set[tuple[int, str]] = set()
        # 上次标记/探测配额恢复的 monotonic 时间戳
        self._quota_last_probe: Dict[tuple[int, str], float] = {}
        # 单次探测租约: key -> (lease_token, monotonic_expiry)，防止并发探测风暴及跨请求误释放
        self._quota_probe_inflight: Dict[tuple[int, str], tuple[object, float]] = {}
        # 连续风控次数，用于递增风控冷却
        self._risk_streak: Dict[tuple[int, str], int] = {}

    @staticmethod
    def _scope(for_image_generation: bool, for_video_generation: bool) -> Optional[str]:
        if for_image_generation:
            return "image"
        if for_video_generation:
            return "video"
        return None

    @staticmethod
    def _normalize_model_bucket(model: Optional[str]) -> Optional[str]:
        """将模型变体归一到共享的上游配额桶，避免同一模型的不同分辨率/比例变体互相绕过冷却。"""
        cleaned = str(model or "").strip().lower()
        if not cleaned:
            return None
        norm = cleaned.replace("_", "-")

        if (
            norm == "nano-banana-3"
            or norm.startswith("nano-banana-3-")
            or norm.startswith("gemini-3.1-flash-image-thinking")
            or norm.startswith("beluga-thinking")
        ):
            return "nano-banana-3"
        if (
            norm.startswith("gemini-3.1-flash-lite-image")
            or norm.startswith("nano-banana-2-lite")
            or norm == "harbor-seal"
        ):
            return "nano-banana-2-lite"
        if (
            norm.startswith("gemini-3.1-flash-image")
            or norm.startswith("nano-banana-2.1")
            or norm == "beluga"
        ):
            return "nano-banana-2.1"
        if (
            norm.startswith("gemini-3.0-pro-image")
            or norm.startswith("nano-banana-pro")
            or norm == "gem-pix-2"
        ):
            return "nano-banana-pro"

        if norm.startswith("gemini-flow-svg"):
            return "flow-svg"
        if norm.startswith("gemini-flow-layers"):
            return "flow-layers"
        if norm.startswith("gemini-flow-segments"):
            return "flow-segments"
        if (
            norm.startswith("gemini-tts")
            or norm.startswith("tts-")
            or norm == "gemini-v4s-tts-flow"
        ):
            return "gemini-tts"

        tokens = [tok for tok in norm.split("-") if tok]
        token_set = set(tokens)

        if norm.startswith("omni-1.1") or norm.startswith("abra"):
            if "extend" in token_set or "extension" in token_set:
                return "omni-1.1-extend"
            return "omni-1.1"
        if (
            norm == "omni"
            or norm.startswith("omni-1.2")
            or norm.startswith("omni-portrait")
            or norm.startswith("omni-landscape")
            or norm.startswith("macaron-cookie")
        ):
            if "extend" in token_set or "extension" in token_set:
                return "omni-1.2-extend"
            return "omni-1.2"
        if norm.startswith("omni-"):
            version = (
                tokens[1]
                if len(tokens) > 1 and any(ch.isdigit() for ch in tokens[1])
                else ""
            )
            base = f"omni-{version}" if version else "omni"
            if "extend" in token_set or "extension" in token_set:
                return f"{base}-extend"
            return base

        if norm == "veo":
            return "veo"
        if norm.startswith("veo-"):
            op = ""
            if "extend" in token_set or "extension" in token_set:
                op = "extend"
            elif "r2v" in token_set:
                op = "r2v"

            if "lite" in token_set:
                tier = "lite"
            elif "fast" in token_set:
                tier = "fast-ultra" if "ultra" in token_set else "fast"
            elif "quality" in token_set:
                tier = "quality"
            elif "ultra" in token_set:
                tier = "ultra"
            elif op and not (token_set & {"3.1", "3", "t2v", "i2v"}):
                tier = ""
            else:
                tier = "quality"

            parts = ["veo"]
            if tier:
                parts.append(tier)
            if op:
                parts.append(op)
            return "-".join(parts)

        return cleaned

    @classmethod
    def _quota_scope_key(
        cls, token_id: int, scope: str, model: Optional[str] = None
    ) -> tuple[int, str]:
        bucket = cls._normalize_model_bucket(model)
        if bucket:
            return (token_id, f"{scope}:{bucket}")
        return (token_id, scope)

    def _matching_cooldown_keys(
        self, token_id: int, scope: Optional[str], model: Optional[str] = None
    ) -> list[tuple[int, str]]:
        if scope is None:
            return []
        bucket = self._normalize_model_bucket(model)
        if bucket:
            return [(token_id, scope), (token_id, f"{scope}:{bucket}")]
        return [(token_id, scope)]

    def _expire_key(self, key: tuple[int, str]) -> None:
        self._quota_cooldown.pop(key, None)
        self._quota_credits.pop(key, None)
        self._quota_exhausted.discard(key)
        self._quota_last_probe.pop(key, None)
        self._quota_probe_inflight.pop(key, None)

    def _is_key_in_cooldown(
        self,
        key: tuple[int, str],
        credits: Optional[int] = None,
        snapshot_started: Optional[float] = None,
    ) -> bool:
        expires_at = self._quota_cooldown.get(key)
        if expires_at is None:
            return False
        if time.monotonic() >= expires_at:
            self._expire_key(key)
            return False
        exhausted_credits = self._quota_credits.get(key)
        if (
            exhausted_credits is not None
            and credits is not None
            and credits > exhausted_credits
            and (
                snapshot_started is None
                or self._quota_last_probe[key] < snapshot_started
            )
        ):
            # 余额比耗尽时高，说明已充值或额度已刷新
            self._expire_key(key)
            return False
        return True

    def _get_active_quota_exhausted_keys(
        self,
        token_id: int,
        scope: Optional[str],
        credits: Optional[int] = None,
        model: Optional[str] = None,
        snapshot_started: Optional[float] = None,
    ) -> list[tuple[int, str]]:
        if scope is None:
            return []
        return [
            key
            for key in self._matching_cooldown_keys(token_id, scope, model=model)
            if self._is_key_in_cooldown(key, credits, snapshot_started)
            and key in self._quota_exhausted
        ]

    def mark_token_quota_exhausted(
        self,
        token_id: int,
        scope: str,
        *,
        model: Optional[str] = None,
        seconds: Optional[float] = None,
        credits: Optional[int] = None,
    ) -> float:
        """标记账号在指定媒体范围或模型配额桶上配额耗尽，在冷却期内跳过该账号。"""
        duration = float(
            PER_MODEL_QUOTA_COOLDOWN_SECONDS if seconds is None else seconds
        )
        key = self._quota_scope_key(token_id, scope, model=model)
        now = time.monotonic()
        self._quota_cooldown[key] = now + duration
        self._quota_exhausted.add(key)
        self._quota_last_probe[key] = now
        self._quota_probe_inflight.pop(key, None)
        if credits is None:
            self._quota_credits.pop(key, None)
        else:
            self._quota_credits[key] = credits
        debug_logger.log_warning(
            f"[LOAD_BALANCER] Token {token_id} {key[1]} 配额耗尽 (余额: {credits})，"
            f"冷却 {int(duration)}s 内优先使用其他账号"
        )
        return duration

    def get_token_quota_exhausted_keys(
        self,
        token_id: int,
        scope: str,
        *,
        model: Optional[str] = None,
        credits: Optional[int] = None,
        lease_token: Optional[object] = None,
    ) -> list[tuple[int, str]]:
        """返回当前生效的限额，排除本次探测仍持有租约的桶。"""
        keys = self._get_active_quota_exhausted_keys(
            token_id, scope, credits=credits, model=model
        )
        return [key for key in keys if not self._owns_probe(key, lease_token)]

    def is_token_quota_exhausted(
        self,
        token_id: int,
        scope: str,
        *,
        model: Optional[str] = None,
        credits: Optional[int] = None,
    ) -> bool:
        """检查 token_id 在 (scope, model) 上是否处于配额耗尽冷却期。"""
        return bool(
            self._get_active_quota_exhausted_keys(
                token_id, scope, credits=credits, model=model
            )
        )

    def clear_token_quota_exhausted(
        self,
        token_id: int,
        scope: Optional[str] = None,
        *,
        model: Optional[str] = None,
    ) -> bool:
        """清除指定账号/范围/模型桶的配额与风控冷却状态。"""
        bucket = self._normalize_model_bucket(model)

        def _matches(key: tuple[int, str]) -> bool:
            if key[0] != token_id:
                return False
            if scope is None:
                return True
            if bucket:
                return key[1] == scope or key[1] == f"{scope}:{bucket}"
            return key[1] == scope or key[1].startswith(f"{scope}:")

        cleared_quota = False
        for key in list(self._quota_exhausted):
            if _matches(key):
                cleared_quota = True
                self._quota_exhausted.discard(key)

        for state in (
            self._quota_cooldown,
            self._quota_credits,
            self._quota_last_probe,
            self._quota_probe_inflight,
            self._risk_streak,
        ):
            for key in list(state):
                if _matches(key):
                    state.pop(key, None)
        return cleared_quota

    def clear_cooldown_after_success(
        self, token_id: int, scope: str, *, model: str, lease_token: Optional[object]
    ) -> None:
        """成功重置风控，配额仅清除本次探测仍持有的桶。"""
        self._risk_streak.pop((token_id, scope), None)
        for key in self._matching_cooldown_keys(token_id, scope, model):
            if key not in self._quota_exhausted:
                self._quota_cooldown.pop(key, None)
            elif lease_token is not None:
                # A long video may finish after the admission lease expires.
                # A replacement probe or newer limit changes/removes the owner.
                latest = self._quota_probe_inflight.get(key)
                if latest is not None and latest[0] == lease_token:
                    self._expire_key(key)

    def _owns_probe(self, key: tuple[int, str], lease_token: Optional[object]) -> bool:
        if lease_token is None:
            return False
        lease = self._get_probe_lease(key)
        return lease is not None and lease[0] == lease_token

    def _get_probe_lease(
        self, key: tuple[int, str], now: Optional[float] = None
    ) -> Optional[tuple[object, float]]:
        entry = self._quota_probe_inflight.get(key)
        if entry is None:
            return None
        current = time.monotonic() if now is None else now
        return entry if entry[1] > current else None

    def _release_claimed_probe_keys(
        self, keys: Iterable[tuple[int, str]], lease_token: Optional[object]
    ) -> None:
        for qkey in keys:
            entry = self._quota_probe_inflight.get(qkey)
            if entry is None:
                continue
            if lease_token is not None and entry[0] != lease_token:
                continue
            self._quota_probe_inflight.pop(qkey, None)

    def is_quota_probe_active(
        self,
        token_id: int,
        scope: str,
        *,
        model: Optional[str] = None,
        lease_token: Optional[object] = None,
    ) -> bool:
        """检查 token_id 当前是否正在执行配额冷却恢复探测；传入 lease_token 时仅匹配对应租约。"""
        now = time.monotonic()
        for key in self._matching_cooldown_keys(token_id, scope, model=model):
            entry = self._get_probe_lease(key, now=now)
            if entry is None:
                continue
            if lease_token is None or entry[0] == lease_token:
                return True
        return False

    def release_quota_probe(
        self,
        token_id: int,
        scope: Optional[str] = None,
        *,
        model: Optional[str] = None,
        lease_token: Optional[object] = None,
        qkeys: Optional[Iterable[tuple[int, str]]] = None,
    ) -> None:
        """释放配额冷却恢复探测的租约；传入 lease_token 时仅释放匹配的租约。"""
        if qkeys is not None:
            target_keys = [key for key in qkeys if key[0] == token_id]
        else:
            bucket = self._normalize_model_bucket(model)
            target_keys = []
            for key in list(self._quota_probe_inflight):
                if key[0] != token_id:
                    continue
                if scope is None:
                    target_keys.append(key)
                elif bucket and key[1] in {scope, f"{scope}:{bucket}"}:
                    target_keys.append(key)
                elif not bucket and (key[1] == scope or key[1].startswith(f"{scope}:")):
                    target_keys.append(key)
        self._release_claimed_probe_keys(target_keys, lease_token)

    def mark_quota_cooldown(
        self,
        token_id: int,
        scope: str,
        seconds: float = QUOTA_COOLDOWN_SECONDS,
        credits: Optional[int] = None,
        model: Optional[str] = None,
    ) -> float:
        """标记账号配额耗尽并进入冷却期（委托给 ``mark_token_quota_exhausted``）。

        默认 ``skip_quota_exhausted=False`` 时该 token 会排在候选末尾作为兜底；
        当调用方传入 ``skip_quota_exhausted=True`` 时会在冷却期内跳过该 token，
        且仅在所有候选均冷却并满足探测间隔（``allow_quota_probe=True``）时允许单次探测恢复。
        传入当时的余额后，余额回升即提前解除冷却。
        """
        return self.mark_token_quota_exhausted(
            token_id,
            scope,
            model=model,
            seconds=seconds,
            credits=credits,
        )

    def update_quota_credit_baseline(
        self, token_id: int, scope: str, credits: int, refresh_started: float
    ) -> None:
        """A refresh must not recreate a cleared limit or overwrite a newer one."""
        key = (token_id, scope)
        if key in self._quota_exhausted and self._quota_last_probe[key] <= refresh_started:
            self._quota_credits[key] = credits
            # Ignore account snapshots taken before the new balance was saved.
            self._quota_last_probe[key] = time.monotonic()

    def mark_risk_cooldown(
        self, token_id: int, scope: str, seconds: Optional[float] = None
    ) -> float:
        """风控拒绝后让该 token 排在候选末尾，连续被拒时冷却递增；不会缩短已有的配额冷却。"""
        key = (token_id, scope)
        streak = self._risk_streak.get(key, 0) + 1
        self._risk_streak[key] = streak
        if seconds is None:
            seconds = min(
                RISK_COOLDOWN_MAX_SECONDS,
                RISK_COOLDOWN_SECONDS * RISK_COOLDOWN_MULTIPLIER ** (streak - 1),
            )
        expires_at = time.monotonic() + seconds
        if self._quota_cooldown.get(key, 0) < expires_at:
            self._quota_cooldown[key] = expires_at
        debug_logger.log_warning(
            f"[LOAD_BALANCER] Token {token_id} {scope} 连续第 {streak} 次触发风控，"
            f"冷却 {int(seconds)}s 内优先使用其他账号"
        )
        return seconds

    def clear_quota_cooldown(
        self,
        token_id: int,
        scope: Optional[str] = None,
        model: Optional[str] = None,
    ) -> bool:
        return self.clear_token_quota_exhausted(token_id, scope=scope, model=model)

    def _in_quota_cooldown(
        self,
        token_id: int,
        scope: Optional[str],
        credits: Optional[int] = None,
        model: Optional[str] = None,
    ) -> bool:
        if scope is None:
            return False
        return any(
            self._is_key_in_cooldown(key, credits=credits)
            for key in self._matching_cooldown_keys(token_id, scope, model=model)
        )

    async def _get_pending_count(
        self, token_id: int, for_image_generation: bool, for_video_generation: bool
    ) -> int:
        async with self._pending_lock:
            if for_image_generation:
                return max(0, int(self._image_pending.get(token_id, 0)))
            if for_video_generation:
                return max(0, int(self._video_pending.get(token_id, 0)))
            return 0

    async def _add_pending(
        self, token_id: int, for_image_generation: bool, for_video_generation: bool
    ):
        async with self._pending_lock:
            if for_image_generation:
                self._image_pending[token_id] = (
                    max(0, int(self._image_pending.get(token_id, 0))) + 1
                )
            elif for_video_generation:
                self._video_pending[token_id] = (
                    max(0, int(self._video_pending.get(token_id, 0))) + 1
                )

    async def release_pending(
        self,
        token_id: int,
        for_image_generation: bool = False,
        for_video_generation: bool = False,
    ):
        async with self._pending_lock:
            if for_image_generation:
                current = max(0, int(self._image_pending.get(token_id, 0)))
                if current <= 1:
                    self._image_pending.pop(token_id, None)
                else:
                    self._image_pending[token_id] = current - 1
            elif for_video_generation:
                current = max(0, int(self._video_pending.get(token_id, 0)))
                if current <= 1:
                    self._video_pending.pop(token_id, None)
                else:
                    self._video_pending[token_id] = current - 1

    async def _get_token_load(
        self, token_id: int, for_image_generation: bool, for_video_generation: bool
    ) -> tuple[int, Optional[int]]:
        """获取 token 当前负载。

        Returns:
            (inflight, remaining)
            remaining 为 None 表示无限制
        """
        if not self.concurrency_manager:
            return 0, None

        if for_image_generation:
            inflight = await self.concurrency_manager.get_image_inflight(token_id)
            remaining = await self.concurrency_manager.get_image_remaining(token_id)
            pending = await self._get_pending_count(token_id, True, False)
            effective_inflight = inflight + pending
            if remaining is not None:
                remaining = max(0, remaining - pending)
            return effective_inflight, remaining

        if for_video_generation:
            inflight = await self.concurrency_manager.get_video_inflight(token_id)
            remaining = await self.concurrency_manager.get_video_remaining(token_id)
            pending = await self._get_pending_count(token_id, False, True)
            effective_inflight = inflight + pending
            if remaining is not None:
                remaining = max(0, remaining - pending)
            return effective_inflight, remaining

        return 0, None

    async def _reserve_slot(
        self, token_id: int, for_image_generation: bool, for_video_generation: bool
    ) -> bool:
        """尝试为当前 token 预占一个生成槽位。"""
        if not self.concurrency_manager:
            return True

        if for_image_generation:
            return await self.concurrency_manager.acquire_image(token_id)

        if for_video_generation:
            return await self.concurrency_manager.acquire_video(token_id)

        return True

    async def _select_round_robin(
        self, tokens: list[dict], scenario: str
    ) -> Optional[dict]:
        """Select candidate in round-robin order for the given scenario."""
        if not tokens:
            return None

        tokens_sorted = sorted(tokens, key=lambda item: item["token"].id or 0)
        async with self._rr_lock:
            last_id = self._round_robin_state.get(scenario)
            start_idx = 0
            if last_id is not None:
                for idx, item in enumerate(tokens_sorted):
                    if item["token"].id == last_id:
                        start_idx = (idx + 1) % len(tokens_sorted)
                        break
            selected = tokens_sorted[start_idx]
            self._round_robin_state[scenario] = selected["token"].id
        return selected

    async def _check_extension_route(self, token: Token) -> tuple[bool, str]:
        """Ensure extension captcha requests are routed to the selected account."""
        if config.captcha_method != "extension":
            return True, ""

        try:
            from .browser_captcha_extension import ExtensionCaptchaService

            service = await ExtensionCaptchaService.get_instance(
                getattr(self.token_manager, "db", None)
            )
            has_connection, route_key = await service.has_connection_for_token(token.id)
            if has_connection:
                return True, ""

            available = service.describe_routes() or "none"
            if route_key:
                return False, f"扩展路由 {route_key} 未连接（可用路由: {available}）"
            return False, f"扩展路由未配置或匿名插件未连接（可用路由: {available}）"
        except Exception as exc:
            return False, f"扩展路由检查失败: {exc}"

    async def select_token(
        self,
        for_image_generation: bool = False,
        for_video_generation: bool = False,
        model: Optional[str] = None,
        reserve: bool = False,
        enforce_concurrency_filter: bool = True,
        track_pending: bool = False,
        exclude_token_ids: Optional[Iterable[int]] = None,
        preferred_token_id: Optional[int] = None,
        required_token_id: Optional[int] = None,
        skip_quota_exhausted: bool = False,
        allow_quota_probe: bool = False,
        probe_lease_out: Optional[Dict[str, Any]] = None,
    ) -> Optional[Token]:
        """
        Select a token using load-aware balancing

        Args:
            for_image_generation: If True, only select tokens with image_enabled=True
            for_video_generation: If True, only select tokens with video_enabled=True
            model: Model name (used to filter tokens and isolate per-model quota cooldowns)
            reserve: Whether to atomically reserve one concurrency slot for the selected token
            enforce_concurrency_filter:
                Whether to pre-filter tokens by current inflight/remaining capacity.
                For reserve=False generation paths, this should usually be False so
                requests can enter the downstream wait queue instead of failing fast.
            track_pending:
                Whether to count the selected token as a queued request immediately.
                This smooths burst distribution before the hard concurrency slot is acquired.
            exclude_token_ids: Tokens to skip (e.g. ones that already failed this request).
            preferred_token_id: Prefer this token if available.
            required_token_id: Only consider the account that owns the selected project.
            skip_quota_exhausted: If True, skip tokens currently in quota cooldown for (scope, model).
            allow_quota_probe:
                When skip_quota_exhausted=True and all candidates are in quota cooldown,
                allow selecting one due candidate to probe quota recovery.
            probe_lease_out:
                Optional dict populated with ``{"qkey", "qkeys", "lease_token"}`` if and
                only if this call claimed a quota recovery probe lease.

        Returns:
            Selected token or None if no available tokens
        """
        if probe_lease_out is not None:
            probe_lease_out.clear()

        debug_logger.log_info(
            f"[LOAD_BALANCER] 开始选择Token (图片生成={for_image_generation}, "
            f"视频生成={for_video_generation}, 模型={model}, 预占槽位={reserve})"
        )

        snapshot_started = time.monotonic()
        active_tokens = await self.token_manager.get_active_tokens()
        debug_logger.log_info(
            f"[LOAD_BALANCER] 获取到 {len(active_tokens)} 个活跃Token"
        )

        if not active_tokens:
            debug_logger.log_info(f"[LOAD_BALANCER] ❌ 没有活跃的Token")
            return None

        available_tokens = []
        filtered_reasons = {}
        required_tier = get_required_paygate_tier_for_model(model)
        excluded = set(exclude_token_ids or ())
        scope = self._scope(for_image_generation, for_video_generation)

        for token in active_tokens:
            if required_token_id is not None and token.id != required_token_id:
                continue
            if token.id in excluded:
                filtered_reasons[token.id] = "本次请求已失败过"
                continue
            normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)
            if model and not supports_model_for_tier(model, normalized_tier):
                filtered_reasons[token.id] = (
                    "账号等级不足，需要 " + get_paygate_tier_label(required_tier)
                )
                continue
            if for_image_generation:
                if not token.image_enabled:
                    filtered_reasons[token.id] = "图片生成已禁用"
                    continue

                route_ok, route_reason = await self._check_extension_route(token)
                if not route_ok:
                    filtered_reasons[token.id] = route_reason
                    continue

                if (
                    enforce_concurrency_filter
                    and self.concurrency_manager
                    and not await self.concurrency_manager.can_use_image(token.id)
                ):
                    filtered_reasons[token.id] = "图片并发已满"
                    continue

            if for_video_generation:
                if not token.video_enabled:
                    filtered_reasons[token.id] = "视频生成已禁用"
                    continue

                route_ok, route_reason = await self._check_extension_route(token)
                if not route_ok:
                    filtered_reasons[token.id] = route_reason
                    continue

                if (
                    enforce_concurrency_filter
                    and self.concurrency_manager
                    and not await self.concurrency_manager.can_use_video(token.id)
                ):
                    filtered_reasons[token.id] = "视频并发已满"
                    continue

            inflight, remaining = await self._get_token_load(
                token.id,
                for_image_generation=for_image_generation,
                for_video_generation=for_video_generation,
            )
            credits = getattr(token, "credits", None)
            quota_exhausted_keys = self._get_active_quota_exhausted_keys(
                token.id,
                scope,
                credits=credits,
                model=model,
                snapshot_started=snapshot_started,
            )
            in_cooldown = bool(quota_exhausted_keys) or self._in_quota_cooldown(
                token.id, scope, model=model
            )
            available_tokens.append(
                {
                    "token": token,
                    "inflight": inflight,
                    "remaining": remaining,
                    "needs_refresh": self.token_manager.needs_at_refresh(token),
                    "quota_cooldown": in_cooldown,
                    "quota_exhausted": bool(quota_exhausted_keys),
                    "quota_exhausted_keys": quota_exhausted_keys,
                    "random": random.random(),
                }
            )

        if filtered_reasons:
            debug_logger.log_info(f"[LOAD_BALANCER] 已过滤Token:")
            for token_id, reason in filtered_reasons.items():
                debug_logger.log_info(f"[LOAD_BALANCER]   - Token {token_id}: {reason}")

        if not available_tokens:
            debug_logger.log_info(
                f"[LOAD_BALANCER] ❌ 没有可用的Token (图片生成={for_image_generation}, 视频生成={for_video_generation})"
            )
            return None

        quota_probe_mode = False
        if skip_quota_exhausted:
            # 续写来源账号进入配额冷却时，只允许该账号按既有间隔探测。
            if preferred_token_id is not None:
                for item in available_tokens:
                    if (
                        item["token"].id == preferred_token_id
                        and item["quota_exhausted"]
                    ):
                        available_tokens = [item]
                        break
            non_exhausted = [
                item for item in available_tokens if not item["quota_exhausted"]
            ]
            if non_exhausted:
                available_tokens = non_exhausted
            elif allow_quota_probe:
                now = time.monotonic()
                eligible_probes = []
                for item in available_tokens:
                    if any(
                        self._get_probe_lease(k, now=now) is not None
                        for k in item["quota_exhausted_keys"]
                    ):
                        continue
                    last_probe = max(
                        (
                            self._quota_last_probe.get(k, 0.0)
                            for k in item["quota_exhausted_keys"]
                        ),
                        default=0.0,
                    )
                    if now - last_probe >= QUOTA_PROBE_INTERVAL_SECONDS:
                        eligible_probes.append((last_probe, item))
                if not eligible_probes:
                    debug_logger.log_info(
                        f"[LOAD_BALANCER] ❌ 所有候选Token均处于配额冷却期且未到探测间隔 "
                        f"(model={model}, scope={scope})"
                    )
                    return None
                eligible_probes.sort(
                    key=lambda pair: (pair[0], pair[1]["token"].id or 0)
                )
                available_tokens = [pair[1] for pair in eligible_probes]
                quota_probe_mode = True
                debug_logger.log_info(
                    f"[LOAD_BALANCER] 🔎 所有候选Token均处于配额冷却期，放行 {len(available_tokens)} 个到期探测候选 "
                    f"(model={model}, scope={scope})"
                )
            else:
                debug_logger.log_info(
                    f"[LOAD_BALANCER] ❌ 剩余候选Token均处于配额冷却期，跳过无效重试 "
                    f"(model={model}, scope={scope})"
                )
                return None

        # 最低 in-flight 优先；有并发上限时，剩余槽位更多的 token 优先；最后随机打散
        if not quota_probe_mode:
            call_mode = config.call_logic_mode
            if call_mode == "polling":
                scenario = "default"
                if for_image_generation:
                    scenario = "image"
                elif for_video_generation:
                    scenario = "video"

                ordered_candidates = []
                round_robin_candidates = [
                    item for item in available_tokens if not item["quota_cooldown"]
                ] or available_tokens
                first_candidate = await self._select_round_robin(
                    round_robin_candidates, scenario
                )
                if first_candidate is not None:
                    ordered_candidates.append(first_candidate)
                    ordered_candidates.extend(
                        item
                        for item in sorted(
                            available_tokens, key=lambda item: item["token"].id or 0
                        )
                        if item["token"].id != first_candidate["token"].id
                    )
                available_tokens = ordered_candidates
            else:
                available_tokens.sort(
                    key=lambda item: (
                        1 if item["needs_refresh"] else 0,
                        item["inflight"],
                        0 if item["remaining"] is None else 1,
                        -(item["remaining"] or 0),
                        item["random"],
                    )
                )

            ready_candidates = [
                item for item in available_tokens if not item["needs_refresh"]
            ]
            refresh_candidates = [
                item for item in available_tokens if item["needs_refresh"]
            ]
            if ready_candidates and refresh_candidates:
                available_tokens = ready_candidates + refresh_candidates

            # 配额冷却中的 token 排到最后（稳定排序，保持上面的顺序）
            available_tokens.sort(key=lambda item: 1 if item["quota_cooldown"] else 0)
        if preferred_token_id is not None:
            available_tokens.sort(
                key=lambda item: 0 if item["token"].id == preferred_token_id else 1
            )

        debug_logger.log_info("[LOAD_BALANCER] 候选Token负载:")
        for item in available_tokens:
            token = item["token"]
            remaining = "unlimited" if item["remaining"] is None else item["remaining"]
            debug_logger.log_info(
                f"[LOAD_BALANCER]   - Token {token.id} ({token.email}) "
                f"inflight={item['inflight']}, remaining={remaining}, "
                f"needs_refresh={item['needs_refresh']}, "
                f"quota_cooldown={item['quota_cooldown']}, credits={token.credits}"
            )

        def quota_blocked(token_id: int, lease: Optional[str]) -> bool:
            return bool(
                skip_quota_exhausted
                and scope
                and self.get_token_quota_exhausted_keys(
                    token_id, scope, model=model, lease_token=lease
                )
            )

        # 只为候选列表中真正尝试到的 token 做 AT 校验，避免每次请求把所有 token 全扫一遍
        for item in available_tokens:
            token = item["token"]
            token_id = token.id
            claimed_probe_keys: list[tuple[int, str]] = []
            claimed_lease_token: Optional[str] = None

            if quota_probe_mode:
                # 前一个候选的校验可能跨过限额更新或清除，不能沿用旧的探测资格。
                probe_keys = self._get_active_quota_exhausted_keys(
                    token_id, scope, model=model
                )
                lease_now = time.monotonic()
                due_before = lease_now - QUOTA_PROBE_INTERVAL_SECONDS
                if any(
                    qkey not in item["quota_exhausted_keys"]
                    or self._get_probe_lease(qkey, now=lease_now) is not None
                    or self._quota_last_probe.get(qkey, 0.0) > due_before
                    for qkey in probe_keys
                ):
                    continue
                claimed_lease_token = uuid.uuid4().hex
                lease_until = lease_now + QUOTA_PROBE_LEASE_SECONDS
                for qkey in probe_keys:
                    self._quota_probe_inflight[qkey] = (
                        claimed_lease_token,
                        lease_until,
                    )
                    claimed_probe_keys.append(qkey)

            try:
                token = await self.token_manager.ensure_valid_token(token)
                if quota_blocked(token_id, claimed_lease_token):
                    self._release_claimed_probe_keys(
                        claimed_probe_keys, claimed_lease_token
                    )
                    if token_id == preferred_token_id:
                        return None
                    continue
                if not token:
                    self._release_claimed_probe_keys(
                        claimed_probe_keys, claimed_lease_token
                    )
                    debug_logger.log_info(
                        f"[LOAD_BALANCER] 跳过 Token {token_id}: AT无效或已过期"
                    )
                    continue

                if reserve and not await self._reserve_slot(
                    token.id, for_image_generation, for_video_generation
                ):
                    self._release_claimed_probe_keys(
                        claimed_probe_keys, claimed_lease_token
                    )
                    debug_logger.log_info(
                        f"[LOAD_BALANCER] 跳过 Token {token.id}: 预占槽位失败"
                    )
                    if token_id == preferred_token_id and quota_blocked(
                        token_id, claimed_lease_token
                    ):
                        return None
                    continue

                if track_pending:
                    await self._add_pending(
                        token.id, for_image_generation, for_video_generation
                    )
                if (reserve or track_pending) and quota_blocked(
                    token_id, claimed_lease_token
                ):
                    self._release_claimed_probe_keys(
                        claimed_probe_keys, claimed_lease_token
                    )
                    if track_pending:
                        await self.release_pending(
                            token_id, for_image_generation, for_video_generation
                        )
                    if reserve and self.concurrency_manager:
                        if for_image_generation:
                            await self.concurrency_manager.release_image(token_id)
                        elif for_video_generation:
                            await self.concurrency_manager.release_video(token_id)
                    if token_id == preferred_token_id:
                        return None
                    continue
            except BaseException:
                self._release_claimed_probe_keys(
                    claimed_probe_keys, claimed_lease_token
                )
                raise

            if quota_probe_mode and claimed_probe_keys:
                now_selected = time.monotonic()
                still_owned_keys = [
                    qkey
                    for qkey in claimed_probe_keys
                    if qkey in self._quota_exhausted
                    and (
                        self._quota_probe_inflight.get(qkey, (None, 0.0))[0]
                        == claimed_lease_token
                    )
                ]
                for qkey in still_owned_keys:
                    self._quota_last_probe[qkey] = now_selected
                if (
                    probe_lease_out is not None
                    and still_owned_keys
                    and claimed_lease_token is not None
                ):
                    probe_lease_out["qkey"] = still_owned_keys[0]
                    probe_lease_out["qkeys"] = list(still_owned_keys)
                    probe_lease_out["lease_token"] = claimed_lease_token

            debug_logger.log_info(
                f"[LOAD_BALANCER] ✅ 已选择Token {token.id} ({token.email}) - "
                f"余额: {token.credits}, inflight={item['inflight']}"
            )
            return token

        debug_logger.log_info(
            f"[LOAD_BALANCER] ❌ 候选Token均不可用 (图片生成={for_image_generation}, 视频生成={for_video_generation})"
        )
        return None

    async def get_unavailable_reason(
        self,
        *,
        for_image_generation: bool = False,
        for_video_generation: bool = False,
        model: Optional[str] = None,
    ) -> Optional[str]:
        """给出更明确的“无可用账号”原因，优先用于分辨率/tier 档位提示。"""
        snapshot_started = time.monotonic()
        active_tokens = await self.token_manager.get_active_tokens()
        if not active_tokens:
            return None

        required_tier = get_required_paygate_tier_for_model(model)
        supported_tokens = []
        for token in active_tokens:
            normalized_tier = normalize_user_paygate_tier(token.user_paygate_tier)
            if model and not supports_model_for_tier(model, normalized_tier):
                continue
            supported_tokens.append(token)

        if model and not supported_tokens:
            tier_label = get_paygate_tier_label(required_tier)
            return f"当前模型需要 {tier_label} 账号，但没有可用的 {tier_label} 账号: {model}"

        capability_tokens = []
        for token in supported_tokens:
            if for_image_generation and not token.image_enabled:
                continue
            if for_video_generation and not token.video_enabled:
                continue
            capability_tokens.append(token)

        if supported_tokens and not capability_tokens:
            if for_image_generation:
                return "当前有符合档位的账号，但图片生成功能已全部禁用。"
            if for_video_generation:
                return "当前有符合档位的账号，但视频生成功能已全部禁用。"

        scope = self._scope(for_image_generation, for_video_generation)
        if capability_tokens and scope is not None:
            all_exhausted = all(
                self._get_active_quota_exhausted_keys(
                    token.id,
                    scope,
                    model=model,
                    credits=getattr(token, "credits", None),
                    snapshot_started=snapshot_started,
                )
                for token in capability_tokens
            )
            if all_exhausted:
                if model:
                    return (
                        f"当前所有可用账号在模型 {model} 上均处于配额/每日限额冷却期，请稍后重试。"
                    )
                return "当前所有可用账号均处于配额冷却期，请稍后重试。"

        return None
