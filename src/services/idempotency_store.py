"""Request idempotency (non-streaming and streaming) and generation result recovery for Flow2API.

Supports optional `Idempotency-Key` and `X-Flow-Request-ID` HTTP headers across
streaming/non-streaming generation and image upsample endpoints:
  - Coalesces concurrent duplicate requests (`singleflight`) so Flow credits are
    never double-charged on parallel retries;
  - Rejects key reuse with mismatched request parameters (`HTTP 409 Conflict`);
  - Persists completed `2xx` JSON responses (and background-driven SSE completions)
    and exposes `lookup()` for `GET /v1/generations/{request_id}`.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import re
import sqlite3
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

log = logging.getLogger(__name__)

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")
DEFAULT_TTL_SECONDS = 7 * 24 * 3600


class InvalidIdempotencyKeyError(ValueError):
    """Raised when `Idempotency-Key` / `X-Flow-Request-ID` is malformed or inconsistent."""


class IdempotencyConflictError(RuntimeError):
    """Raised when an existing idempotency key is reused with a different request payload."""


def extract_request_id_from_headers(headers: Mapping[str, str]) -> Optional[str]:
    """Extract and validate `Idempotency-Key` or `X-Flow-Request-ID` from HTTP headers."""
    idem_key = str(headers.get("idempotency-key") or headers.get("Idempotency-Key") or "").strip()
    flow_req_id = str(headers.get("x-flow-request-id") or headers.get("X-Flow-Request-ID") or "").strip()

    if idem_key and flow_req_id and idem_key != flow_req_id:
        raise InvalidIdempotencyKeyError(
            "Conflicting Idempotency-Key and X-Flow-Request-ID header values"
        )

    chosen = idem_key or flow_req_id
    if not chosen:
        return None
    if not REQUEST_ID_PATTERN.fullmatch(chosen):
        raise InvalidIdempotencyKeyError(
            "Idempotency key must match [A-Za-z0-9_.:-]{8,128}"
        )
    return chosen


def build_generation_fingerprint(
    *,
    endpoint: str,
    model: str,
    prompt: str,
    images: Optional[Iterable[bytes]] = None,
    video_media_id: Optional[str] = None,
    thinking_level: Optional[str] = None,
    segment_edits: Optional[Any] = None,
    aspect_ratio_override: Optional[str] = None,
) -> str:
    """Compute a compact deterministic SHA-256 fingerprint for a generation request."""
    image_hashes: List[str] = [
        hashlib.sha256(img).hexdigest() for img in (images or []) if img is not None
    ]
    envelope = {
        "endpoint": endpoint,
        "model": model,
        "prompt": prompt,
        "images": image_hashes,
        "video_media_id": video_media_id,
        "thinking_level": thinking_level,
        "segment_edits": segment_edits,
        "aspect_ratio_override": aspect_ratio_override,
    }
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_upsample_fingerprint(
    *,
    endpoint: str,
    media_id: Optional[str],
    image_bytes: Optional[bytes],
    resolution: str,
    aspect_ratio: Optional[str],
) -> str:
    """Compute a deterministic SHA-256 fingerprint for an image upsample request."""
    img_hash = hashlib.sha256(image_bytes).hexdigest() if image_bytes else None
    envelope = {
        "endpoint": endpoint,
        "media_id": (media_id or "").strip() or None,
        "image_hash": img_hash,
        "resolution": str(resolution or "").strip().lower(),
        "aspect_ratio": (aspect_ratio or "").strip() or None,
    }
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IdempotencyStore:
    """SQLite-backed (with in-memory fallback) store for idempotent API responses."""

    def __init__(self, db_path: Optional[str] = None, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        cleaned = str(db_path or "").strip()
        self.db_path: Optional[str] = (
            None if (not cleaned or cleaned == ":memory:" or "mode=memory" in cleaned) else cleaned
        )
        self.ttl_seconds = max(60, int(ttl_seconds))
        self._schema_ready = False
        self._mem: Dict[str, Dict[str, Any]] = {}
        self._in_flight: Dict[str, str] = {}
        self._stream_events: Dict[str, asyncio.Event] = {}
        self._locks: Dict[str, List[Any]] = {}
        self._last_prune_ts = 0.0

    def _connect(self) -> sqlite3.Connection:
        assert self.db_path is not None
        con = sqlite3.connect(self.db_path, timeout=5.0)
        con.execute("PRAGMA busy_timeout = 5000")
        if not self._schema_ready:
            try:
                con.execute(
                    """CREATE TABLE IF NOT EXISTS flow_idempotency_records (
                        request_id TEXT PRIMARY KEY,
                        endpoint TEXT NOT NULL,
                        request_fingerprint TEXT NOT NULL,
                        status_code INTEGER NOT NULL,
                        response_json TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )"""
                )
                con.execute(
                    """CREATE INDEX IF NOT EXISTS idx_flow_idempotency_created_at
                    ON flow_idempotency_records (created_at)"""
                )
                con.commit()
                self._schema_ready = True
            except Exception:
                con.close()
                raise
        return con

    def _maybe_prune(self, now: float) -> None:
        if now - self._last_prune_ts < 600.0:
            return
        self._last_prune_ts = now
        cutoff = now - self.ttl_seconds
        expired = [k for k, rec in self._mem.items() if float(rec.get("created_at", 0.0)) < cutoff]
        for k in expired:
            self._mem.pop(k, None)
        if self.db_path is None:
            return
        try:
            con = self._connect()
            try:
                con.execute("DELETE FROM flow_idempotency_records WHERE created_at < ?", (cutoff,))
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:
            pass

    def _get_stored(self, request_id: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        self._maybe_prune(now)
        cutoff = now - self.ttl_seconds

        mem_rec = self._mem.get(request_id)
        if mem_rec is not None:
            if float(mem_rec.get("created_at", 0.0)) >= cutoff:
                return mem_rec
            self._mem.pop(request_id, None)

        if self.db_path is None:
            return None

        try:
            con = self._connect()
            try:
                row = con.execute(
                    """SELECT endpoint, request_fingerprint, status_code, response_json, created_at
                    FROM flow_idempotency_records WHERE request_id = ?""",
                    (request_id,),
                ).fetchone()
            finally:
                con.close()
            if not row:
                return None
            created_at = float(row[4])
            if created_at < cutoff:
                return None
            rec = {
                "request_id": request_id,
                "endpoint": str(row[0]),
                "request_fingerprint": str(row[1]),
                "status_code": int(row[2]),
                "response": json.loads(row[3]),
                "created_at": created_at,
            }
            self._mem[request_id] = rec
            return rec
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            log.warning("[IDEMPOTENCY] Read unavailable: %s", type(exc).__name__)
            return None

    def _put_stored(
        self,
        *,
        request_id: str,
        endpoint: str,
        fingerprint: str,
        status_code: int,
        response: Dict[str, Any],
    ) -> None:
        now = time.time()
        rec = {
            "request_id": request_id,
            "endpoint": endpoint,
            "request_fingerprint": fingerprint,
            "status_code": int(status_code),
            "response": response,
            "created_at": now,
        }
        self._mem[request_id] = rec
        if self.db_path is None:
            return
        try:
            serialized = json.dumps(response, ensure_ascii=False)
            con = self._connect()
            try:
                con.execute(
                    """INSERT OR REPLACE INTO flow_idempotency_records
                    (request_id, endpoint, request_fingerprint, status_code, response_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (request_id, endpoint, fingerprint, int(status_code), serialized, now),
                )
                con.commit()
            finally:
                con.close()
        except (sqlite3.Error, TypeError) as exc:
            log.warning("[IDEMPOTENCY] Write unavailable: %s", type(exc).__name__)

    @asynccontextmanager
    async def _singleflight(self, request_id: str):
        entry = self._locks.setdefault(request_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0:
                self._locks.pop(request_id, None)

    async def execute(
        self,
        *,
        request_id: str,
        endpoint: str,
        fingerprint: str,
        compute: Callable[[], Awaitable[Tuple[int, Dict[str, Any]]]],
    ) -> Tuple[int, Dict[str, Any], bool]:
        """Run `compute()` idempotently, returning `(status_code, payload, replayed)`."""
        in_flight_fp = self._in_flight.get(request_id)
        if in_flight_fp is not None:
            if in_flight_fp != fingerprint:
                raise IdempotencyConflictError(
                    f"Idempotency key '{request_id}' is currently in flight with different request parameters"
                )
            stream_evt = self._stream_events.get(request_id)
            if stream_evt is not None:
                await stream_evt.wait()

        async with self._singleflight(request_id):
            existing = self._get_stored(request_id)
            if existing is not None:
                if existing["request_fingerprint"] != fingerprint:
                    raise IdempotencyConflictError(
                        f"Idempotency key '{request_id}' was already used with different request parameters"
                    )
                return existing["status_code"], existing["response"], True

            self._in_flight[request_id] = fingerprint
            try:
                status_code, payload = await compute()
            finally:
                self._in_flight.pop(request_id, None)

            if 200 <= int(status_code) < 300 and isinstance(payload, dict) and "error" not in payload:
                self._put_stored(
                    request_id=request_id,
                    endpoint=endpoint,
                    fingerprint=fingerprint,
                    status_code=int(status_code),
                    response=payload,
                )
            return int(status_code), payload, False

    async def prepare_stream(
        self,
        *,
        request_id: str,
        endpoint: str,
        fingerprint: str,
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[asyncio.Event]]:
        """Claim leadership, coalesce onto an active stream, or replay a completed stream."""
        async with self._singleflight(request_id):
            existing = self._get_stored(request_id)
            if existing is not None:
                if existing["request_fingerprint"] != fingerprint:
                    raise IdempotencyConflictError(
                        f"Idempotency key '{request_id}' was already used with different request parameters"
                    )
                return "replay", existing["response"], None

            in_flight_fp = self._in_flight.get(request_id)
            if in_flight_fp is not None:
                if in_flight_fp != fingerprint:
                    raise IdempotencyConflictError(
                        f"Idempotency key '{request_id}' is currently in flight with different request parameters"
                    )
                evt = self._stream_events.setdefault(request_id, asyncio.Event())
                return "wait", None, evt

            self._in_flight[request_id] = fingerprint
            evt = asyncio.Event()
            self._stream_events[request_id] = evt
            return "leader", None, evt

    def finish_stream(
        self,
        *,
        request_id: str,
        endpoint: str,
        fingerprint: str,
        status_code: int,
        response: Optional[Dict[str, Any]],
    ) -> None:
        """Finalize an active SSE leader stream, persisting 2xx responses and releasing waiters."""
        try:
            if (
                200 <= int(status_code) < 300
                and isinstance(response, dict)
                and "error" not in response
            ):
                self._put_stored(
                    request_id=request_id,
                    endpoint=endpoint,
                    fingerprint=fingerprint,
                    status_code=int(status_code),
                    response=response,
                )
        finally:
            self._in_flight.pop(request_id, None)
            evt = self._stream_events.pop(request_id, None)
            if evt is not None:
                evt.set()

    def lookup(self, request_id: str) -> Optional[Dict[str, Any]]:
        """Inspect a request record by `request_id` for `GET /v1/generations/{request_id}`."""
        if not REQUEST_ID_PATTERN.fullmatch(str(request_id or "").strip()):
            raise InvalidIdempotencyKeyError(
                "request_id must match [A-Za-z0-9_.:-]{8,128}"
            )
        existing = self._get_stored(request_id)
        if existing is not None:
            out: Dict[str, Any] = {
                "request_id": request_id,
                "status": "completed",
                "endpoint": existing["endpoint"],
                "status_code": existing["status_code"],
                "created_at": existing["created_at"],
                "response": existing["response"],
            }
            resp = existing["response"]
            if isinstance(resp, dict):
                if resp.get("url"):
                    out["url"] = resp["url"]
                if resp.get("choices"):
                    out["choices"] = resp["choices"]
            return out

        if request_id in self._in_flight:
            return {
                "request_id": request_id,
                "status": "processing",
            }
        return None


_SHARED_STORES: Dict[str, IdempotencyStore] = {}


def resolve_idempotency_store(owner: Any) -> IdempotencyStore:
    """Resolve a persistent SQLite store when `owner.db.db_path` is a file, else instance-local store."""
    db = getattr(owner, "db", None) if owner is not None else None
    db_path = str(getattr(db, "db_path", "") or "").strip() if db is not None else ""
    if db_path and db_path != ":memory:" and "mode=memory" not in db_path:
        store = _SHARED_STORES.get(db_path)
        if store is None:
            store = IdempotencyStore(db_path)
            _SHARED_STORES[db_path] = store
        return store

    if owner is not None:
        inst_store = getattr(owner, "_ephemeral_idempotency_store", None)
        if isinstance(inst_store, IdempotencyStore):
            return inst_store
        inst_store = IdempotencyStore(None)
        try:
            setattr(owner, "_ephemeral_idempotency_store", inst_store)
        except Exception:
            pass
        return inst_store

    return IdempotencyStore(None)
