"""Persistent reference-image upload cache and pooled project affinity for Flow2API.

Reuses uploaded Flow `media_id` assets across pooled projects of the same Google
account (`token_id`) and coalesces concurrent identical image uploads via an
async singleflight lock. When `db` is absent or in-memory (e.g. unit tests),
falls back to an instance-scoped in-memory cache with zero cross-test leakage.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger(__name__)

CacheKey = Tuple[str, str, str, str]


def normalize_upload_aspect_ratio(aspect_ratio: Optional[str]) -> str:
    """Normalize video/image aspect ratio identifiers to canonical image form."""
    raw = str(aspect_ratio or "IMAGE_ASPECT_RATIO_LANDSCAPE").strip()
    if raw.startswith("VIDEO_"):
        raw = raw.replace("VIDEO_", "IMAGE_", 1)
    return raw or "IMAGE_ASPECT_RATIO_LANDSCAPE"


class UploadMediaCache:
    """Content-addressed (`sha256`) cache mapping uploaded reference images to Flow `media_id`."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        cleaned = str(db_path or "").strip()
        self.db_path: Optional[str] = (
            None if (not cleaned or cleaned == ":memory:" or "mode=memory" in cleaned) else cleaned
        )
        self._schema_ready = False
        self._mem: Dict[CacheKey, Tuple[str, float]] = {}
        self._locks: Dict[Tuple[str, ...], List[Any]] = {}

    @staticmethod
    def key(
        token_id: Optional[Any],
        project_id: Optional[str],
        image_bytes: bytes,
        aspect_ratio: Optional[str],
    ) -> CacheKey:
        tok = "" if token_id is None else str(token_id).strip()
        proj = str(project_id or "").strip()
        digest = hashlib.sha256(image_bytes).hexdigest()
        norm_aspect = normalize_upload_aspect_ratio(aspect_ratio)
        return (tok, proj, digest, norm_aspect)

    def _connect(self) -> sqlite3.Connection:
        assert self.db_path is not None
        con = sqlite3.connect(self.db_path, timeout=5.0)
        con.execute("PRAGMA busy_timeout = 5000")
        if not self._schema_ready:
            try:
                con.execute(
                    """CREATE TABLE IF NOT EXISTS flow_upload_cache (
                        token_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        image_hash TEXT NOT NULL,
                        aspect_ratio TEXT NOT NULL,
                        media_id TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY (token_id, project_id, image_hash, aspect_ratio)
                    )"""
                )
                con.execute(
                    """CREATE INDEX IF NOT EXISTS idx_flow_upload_cache_account_image
                    ON flow_upload_cache (token_id, image_hash, aspect_ratio, created_at)"""
                )
                con.commit()
                self._schema_ready = True
            except Exception:
                con.close()
                raise
        return con

    def get(self, key: CacheKey) -> Optional[str]:
        tok, proj, digest, aspect = key
        mem_hit = self._mem.get(key)
        if mem_hit:
            return mem_hit[0]

        if tok:
            best_media: Optional[str] = None
            best_ts = -1.0
            for (k_tok, _, k_digest, k_aspect), (m_id, created_at) in self._mem.items():
                if k_tok == tok and k_digest == digest and k_aspect == aspect and created_at > best_ts:
                    best_media = m_id
                    best_ts = created_at
            if best_media:
                return best_media

        if self.db_path is None:
            return None

        try:
            con = self._connect()
            try:
                row = con.execute(
                    """SELECT media_id, created_at FROM flow_upload_cache
                    WHERE token_id = ? AND project_id = ? AND image_hash = ? AND aspect_ratio = ?""",
                    key,
                ).fetchone()
                if row and row[0]:
                    self._mem[key] = (str(row[0]), float(row[1]))
                    return str(row[0])

                # Flow media assets belong to the Google account (`token_id`) and can be
                # referenced across pooled projects owned by the same account.
                if tok:
                    row = con.execute(
                        """SELECT media_id, created_at, project_id FROM flow_upload_cache
                        WHERE token_id = ? AND image_hash = ? AND aspect_ratio = ?
                        ORDER BY created_at DESC LIMIT 1""",
                        (tok, digest, aspect),
                    ).fetchone()
                    if row and row[0]:
                        self._mem[(tok, str(row[2]), digest, aspect)] = (str(row[0]), float(row[1]))
                        return str(row[0])
                return None
            finally:
                con.close()
        except sqlite3.Error as exc:
            log.warning("[UPLOAD CACHE] Read unavailable: %s", type(exc).__name__)
            return None

    def put(self, key: CacheKey, media_id: Optional[str]) -> None:
        cleaned_id = str(media_id or "").strip()
        if not cleaned_id:
            return
        now = time.time()
        self._mem[key] = (cleaned_id, now)
        if self.db_path is None:
            return
        try:
            con = self._connect()
            try:
                con.execute(
                    """INSERT OR REPLACE INTO flow_upload_cache
                    (token_id, project_id, image_hash, aspect_ratio, media_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (*key, cleaned_id, now),
                )
                con.commit()
            finally:
                con.close()
        except sqlite3.Error as exc:
            log.warning("[UPLOAD CACHE] Write unavailable: %s", type(exc).__name__)

    def invalidate(
        self,
        *,
        token_id: Optional[Any] = None,
        media_id: Optional[str] = None,
        key: Optional[CacheKey] = None,
    ) -> None:
        """Remove stale cache entries if an upstream asset is deleted or rejected."""
        if key is not None:
            self._mem.pop(key, None)
        if media_id:
            tok_str = None if token_id is None else str(token_id).strip()
            stale_keys = [
                k
                for k, (m_id, _) in self._mem.items()
                if m_id == media_id and (tok_str is None or k[0] == tok_str)
            ]
            for sk in stale_keys:
                self._mem.pop(sk, None)

        if self.db_path is None:
            return
        try:
            con = self._connect()
            try:
                if key is not None:
                    con.execute(
                        """DELETE FROM flow_upload_cache
                        WHERE token_id = ? AND project_id = ? AND image_hash = ? AND aspect_ratio = ?""",
                        key,
                    )
                if media_id:
                    if token_id is not None:
                        con.execute(
                            "DELETE FROM flow_upload_cache WHERE token_id = ? AND media_id = ?",
                            (str(token_id).strip(), media_id),
                        )
                    else:
                        con.execute("DELETE FROM flow_upload_cache WHERE media_id = ?", (media_id,))
                con.commit()
            finally:
                con.close()
        except sqlite3.Error as exc:
            log.warning("[UPLOAD CACHE] Invalidate unavailable: %s", type(exc).__name__)

    def preferred_project(
        self,
        token_id: Optional[Any],
        project_ids: List[str],
        images: Iterable[bytes],
    ) -> Optional[str]:
        """Return the pooled project ID holding the most cached images for `token_id`, or None."""
        tok = "" if token_id is None else str(token_id).strip()
        if not tok or not project_ids:
            return None
        hashes = {hashlib.sha256(img).hexdigest() for img in (images or []) if img}
        if not hashes:
            return None

        matches: Dict[str, set] = {pid: set() for pid in project_ids}
        for (k_tok, k_proj, k_digest, _), _ in self._mem.items():
            if k_tok == tok and k_proj in matches and k_digest in hashes:
                matches[k_proj].add(k_digest)

        if self.db_path is not None:
            try:
                con = self._connect()
                try:
                    rows = con.execute(
                        "SELECT project_id, image_hash FROM flow_upload_cache WHERE token_id = ?",
                        (tok,),
                    ).fetchall()
                finally:
                    con.close()
                for proj, img_hash in rows:
                    if proj in matches and img_hash in hashes:
                        matches[proj].add(img_hash)
            except sqlite3.Error as exc:
                log.warning("[UPLOAD CACHE] Project affinity lookup unavailable: %s", type(exc).__name__)

        best = max(project_ids, key=lambda pid: len(matches[pid]))
        return best if matches[best] else None

    @asynccontextmanager
    async def singleflight(self, key: CacheKey):
        """Coalesce concurrent uploads of the same image on the same account/project."""
        lock_key: Tuple[str, ...] = (key[0], key[2], key[3]) if key[0] else key
        entry = self._locks.setdefault(lock_key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0:
                self._locks.pop(lock_key, None)


_SHARED_CACHES: Dict[str, UploadMediaCache] = {}


def resolve_upload_cache(owner: Any) -> UploadMediaCache:
    """Resolve a persistent SQLite cache when `owner.db.db_path` is a file, else instance-local cache."""
    db = getattr(owner, "db", None) if owner is not None else None
    db_path = str(getattr(db, "db_path", "") or "").strip() if db is not None else ""
    if db_path and db_path != ":memory:" and "mode=memory" not in db_path:
        cache = _SHARED_CACHES.get(db_path)
        if cache is None:
            cache = UploadMediaCache(db_path)
            _SHARED_CACHES[db_path] = cache
        return cache

    if owner is not None:
        inst_cache = getattr(owner, "_ephemeral_upload_cache", None)
        if isinstance(inst_cache, UploadMediaCache):
            return inst_cache
        inst_cache = UploadMediaCache(None)
        try:
            setattr(owner, "_ephemeral_upload_cache", inst_cache)
        except Exception:
            pass
        return inst_cache

    return UploadMediaCache(None)
