"""FIFO global concurrency gate for Flow image generation and heavy tool RPCs."""

from __future__ import annotations

import asyncio
import os
from collections import deque
from contextlib import asynccontextmanager
from typing import Deque, Dict, Optional


class ImageGenerationGateTimeoutError(TimeoutError):
    """Raised when waiting for a generation gate slot exceeds the configured timeout."""


class ImageGenerationGate:
    """Strict FIFO async concurrency limiter with cancellation-safe slot handoff."""

    def __init__(
        self,
        max_concurrency: Optional[int] = None,
        default_timeout: Optional[float] = None,
    ) -> None:
        if max_concurrency is None:
            raw = os.environ.get("FLOW2API_IMAGE_MAX_CONCURRENCY", "4").strip()
            try:
                max_concurrency = int(raw)
            except ValueError:
                max_concurrency = 4
        if default_timeout is None:
            raw_t = os.environ.get("FLOW2API_IMAGE_GATE_TIMEOUT", "180").strip()
            try:
                default_timeout = float(raw_t)
            except ValueError:
                default_timeout = 180.0

        self.max_concurrency = int(max_concurrency)
        self.default_timeout = float(default_timeout)
        self._active = 0
        self._waiters: Deque[asyncio.Future[None]] = deque()
        self._total_acquired = 0
        self._total_timeouts = 0
        self._total_cancelled = 0

    def _grant_next_waiter(self) -> None:
        """Hand off one freed slot to the oldest still-pending FIFO waiter."""
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._active += 1
                self._total_acquired += 1
                waiter.set_result(None)
                return

    def _release_slot(self) -> None:
        self._active = max(0, self._active - 1)
        if self.max_concurrency > 0 and self._active < self.max_concurrency:
            self._grant_next_waiter()

    @asynccontextmanager
    async def acquire(self, timeout: Optional[float] = None):
        """Acquire a generation slot in FIFO order; bypass when max_concurrency <= 0."""
        if self.max_concurrency <= 0:
            yield
            return

        effective_timeout = (
            self.default_timeout if timeout is None else float(timeout)
        )

        if self._active < self.max_concurrency and not self._waiters:
            self._active += 1
            self._total_acquired += 1
        else:
            loop = asyncio.get_running_loop()
            waiter: asyncio.Future[None] = loop.create_future()
            self._waiters.append(waiter)
            try:
                if effective_timeout > 0:
                    await asyncio.wait_for(
                        asyncio.shield(waiter), timeout=effective_timeout
                    )
                else:
                    await waiter
            except asyncio.TimeoutError as exc:
                self._total_timeouts += 1
                if waiter in self._waiters:
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
                if waiter.done() and not waiter.cancelled():
                    self._release_slot()
                else:
                    waiter.cancel()
                raise ImageGenerationGateTimeoutError(
                    f"Image generation concurrency gate timed out after {effective_timeout:.1f}s "
                    f"(max_concurrency={self.max_concurrency}, active={self._active}, queued={len(self._waiters)})"
                ) from exc
            except asyncio.CancelledError:
                self._total_cancelled += 1
                if waiter in self._waiters:
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
                if waiter.done() and not waiter.cancelled():
                    self._release_slot()
                else:
                    waiter.cancel()
                raise

        try:
            yield
        finally:
            self._release_slot()

    def stats(self) -> Dict[str, int | float]:
        return {
            "max_concurrency": self.max_concurrency,
            "default_timeout_seconds": self.default_timeout,
            "active": self._active,
            "queued": len(self._waiters),
            "total_acquired": self._total_acquired,
            "total_timeouts": self._total_timeouts,
            "total_cancelled": self._total_cancelled,
        }


_GLOBAL_IMAGE_GATE: Optional[ImageGenerationGate] = None


def get_image_generation_gate() -> ImageGenerationGate:
    global _GLOBAL_IMAGE_GATE
    if _GLOBAL_IMAGE_GATE is None:
        _GLOBAL_IMAGE_GATE = ImageGenerationGate()
    return _GLOBAL_IMAGE_GATE
