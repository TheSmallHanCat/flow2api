"""Lightweight in-memory graceful drain manager for zero-drop restarts and deployments."""

from contextlib import asynccontextmanager
import time
from typing import Any, AsyncIterator, Callable, Dict, Optional

DEFAULT_RETRY_AFTER_SECONDS = 5
MIN_RETRY_AFTER_SECONDS = 1
MAX_RETRY_AFTER_SECONDS = 300

DEFAULT_TTL_SECONDS = 600
MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 86400

MAX_REASON_LENGTH = 200


def _clamp_int(value: Optional[int], default: int, minimum: int, maximum: int) -> int:
    if value is None:
        value = default
    return max(minimum, min(maximum, int(value)))


class GenerationDrainingError(RuntimeError):
    """Raised when a new generation request is rejected while drain mode is active."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: int = DEFAULT_RETRY_AFTER_SECONDS,
    ):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class DrainManager:
    """Tracks in-flight generation requests and gates new traffic during graceful drains."""

    def __init__(
        self,
        *,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ):
        self._clock = clock
        self._wall_clock = wall_clock
        self._enabled: bool = False
        self._reason: Optional[str] = None
        self._retry_after_seconds: int = DEFAULT_RETRY_AFTER_SECONDS
        self._ttl_seconds: int = DEFAULT_TTL_SECONDS
        self._in_flight: int = 0
        self._rejected_count: int = 0
        self._enabled_at: Optional[float] = None
        self._expires_at: Optional[float] = None
        self._expires_mono: Optional[float] = None

    def _now_monotonic(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _now_wall(self) -> float:
        return self._wall_clock() if self._wall_clock is not None else time.time()

    def _clear_drain_state(self) -> None:
        self._enabled = False
        self._reason = None
        self._enabled_at = None
        self._expires_at = None
        self._expires_mono = None

    def _maybe_expire(self) -> None:
        if (
            self._enabled
            and self._expires_mono is not None
            and self._now_monotonic() >= self._expires_mono
        ):
            self._clear_drain_state()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def rejected_count(self) -> int:
        return self._rejected_count

    def is_draining(self) -> bool:
        """Return True while drain mode is active and before its TTL expires."""
        self._maybe_expire()
        return self._enabled

    def get_drain_message(self) -> str:
        suffix = f" ({self._reason})" if self._reason else ""
        return (
            f"Server is draining for maintenance/deploy{suffix}. "
            f"Please retry after {self._retry_after_seconds}s."
        )

    def set_draining(
        self,
        enabled: bool,
        *,
        reason: Optional[str] = None,
        retry_after_seconds: Optional[int] = DEFAULT_RETRY_AFTER_SECONDS,
        ttl_seconds: Optional[int] = DEFAULT_TTL_SECONDS,
    ) -> Dict[str, Any]:
        """Enable or disable in-memory drain mode and return the updated status snapshot."""
        if enabled:
            cleaned_reason = (
                str(reason).strip()[:MAX_REASON_LENGTH] if reason is not None else ""
            )
            clamped_retry_after = _clamp_int(
                retry_after_seconds,
                DEFAULT_RETRY_AFTER_SECONDS,
                MIN_RETRY_AFTER_SECONDS,
                MAX_RETRY_AFTER_SECONDS,
            )
            clamped_ttl = _clamp_int(
                ttl_seconds,
                DEFAULT_TTL_SECONDS,
                MIN_TTL_SECONDS,
                MAX_TTL_SECONDS,
            )
            now_mono = self._now_monotonic()
            now_wall = self._now_wall()
            self._enabled = True
            self._reason = cleaned_reason or None
            self._retry_after_seconds = clamped_retry_after
            self._ttl_seconds = clamped_ttl
            self._enabled_at = now_wall
            self._expires_at = now_wall + clamped_ttl
            self._expires_mono = now_mono + clamped_ttl
        else:
            self._clear_drain_state()
        return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        """Return current drain state, TTL countdown, and in-flight request count."""
        self._maybe_expire()
        remaining_ttl_seconds: Optional[float] = None
        if self._enabled and self._expires_mono is not None:
            remaining_ttl_seconds = round(
                max(0.0, self._expires_mono - self._now_monotonic()),
                1,
            )
        return {
            "enabled": self._enabled,
            "reason": self._reason,
            "retry_after_seconds": self._retry_after_seconds,
            "ttl_seconds": self._ttl_seconds,
            "in_flight": self._in_flight,
            "drained": self._in_flight == 0,
            "rejected_count": self._rejected_count,
            "enabled_at": self._enabled_at,
            "expires_at": self._expires_at,
            "remaining_ttl_seconds": remaining_ttl_seconds,
        }

    def ensure_not_draining(self) -> None:
        """Raise GenerationDrainingError immediately if drain mode is active."""
        if not self.is_draining():
            return
        self._rejected_count += 1
        raise GenerationDrainingError(
            self.get_drain_message(),
            retry_after_seconds=self._retry_after_seconds,
        )

    @asynccontextmanager
    async def track_request(self) -> AsyncIterator[None]:
        """Reject new requests while draining; otherwise track in_flight until completion."""
        self.ensure_not_draining()
        self._in_flight += 1
        try:
            yield
        finally:
            self._in_flight = max(0, self._in_flight - 1)


drain_manager = DrainManager()
