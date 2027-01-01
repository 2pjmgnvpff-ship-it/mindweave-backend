"""Thread- and async-safe bounded short-TTL in-memory decrypted media cache (`Part II #11`).

Eliminates the 25x HTTP 206 WebKit `AVPlayer` full-S3-fetch and full-AES-256-GCM-decrypt storm
while enforcing strict tenant isolation, zero-disk persistence, 60s TTL, max 16 blobs / 32 MiB cap,
and immediate invalidation on delete / undo / cryptographic forget.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

DEFAULT_MEDIA_CACHE_TTL_SECONDS: float = 60.0
DEFAULT_MEDIA_CACHE_MAX_ENTRIES: int = 16
DEFAULT_MEDIA_CACHE_MAX_BYTES: int = 32 * 1024 * 1024  # 32 MiB

DecryptedMediaCacheKey = tuple[UUID, UUID, str]


@dataclass(frozen=True, slots=True)
class _CachedMediaBlob:
    plaintext: bytes
    content_type: str
    expires_at_monotonic: float

    @property
    def size_bytes(self) -> int:
        return len(self.plaintext)


class DecryptedMediaCache:
    """Bounded thread/async-safe LRU+TTL in-memory cache for decrypted media blobs."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_MEDIA_CACHE_TTL_SECONDS,
        max_entries: int = DEFAULT_MEDIA_CACHE_MAX_ENTRIES,
        max_total_bytes: int = DEFAULT_MEDIA_CACHE_MAX_BYTES,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._max_entries = max(1, int(max_entries))
        self._max_total_bytes = max(1, int(max_total_bytes))
        self._clock = monotonic_clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[DecryptedMediaCacheKey, _CachedMediaBlob] = OrderedDict()
        self._total_bytes = 0
        self._inflight_locks: dict[DecryptedMediaCacheKey, tuple[int, asyncio.Lock]] = {}

    def _evict_expired_locked(self, now_mono: float) -> None:
        expired_keys = [
            k for k, entry in self._entries.items() if entry.expires_at_monotonic <= now_mono
        ]
        for k in expired_keys:
            removed = self._entries.pop(k, None)
            if removed is not None:
                self._total_bytes = max(0, self._total_bytes - removed.size_bytes)

    def get(self, key: DecryptedMediaCacheKey) -> tuple[bytes, str] | None:
        now_mono = self._clock()
        with self._lock:
            self._evict_expired_locked(now_mono)
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry.plaintext, entry.content_type

    def put(
        self,
        key: DecryptedMediaCacheKey,
        *,
        plaintext: bytes,
        content_type: str,
    ) -> bool:
        blob_len = len(plaintext)
        if blob_len > self._max_total_bytes:
            return False

        now_mono = self._clock()
        new_entry = _CachedMediaBlob(
            plaintext=plaintext,
            content_type=content_type,
            expires_at_monotonic=now_mono + self._ttl_seconds,
        )
        with self._lock:
            self._evict_expired_locked(now_mono)
            existing = self._entries.pop(key, None)
            if existing is not None:
                self._total_bytes = max(0, self._total_bytes - existing.size_bytes)

            while self._entries and (
                len(self._entries) >= self._max_entries
                or (self._total_bytes + blob_len) > self._max_total_bytes
            ):
                _, evicted = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - evicted.size_bytes)

            self._entries[key] = new_entry
            self._total_bytes += blob_len
            return True

    async def get_or_load(
        self,
        key: DecryptedMediaCacheKey,
        loader: Callable[[], Awaitable[tuple[bytes, str]]],
    ) -> tuple[bytes, str]:
        hit = self.get(key)
        if hit is not None:
            return hit

        loop_id = id(asyncio.get_running_loop())
        with self._lock:
            existing_lock = self._inflight_locks.get(key)
            if existing_lock is not None and existing_lock[0] == loop_id:
                async_lock = existing_lock[1]
            else:
                async_lock = asyncio.Lock()
                self._inflight_locks[key] = (loop_id, async_lock)

        try:
            async with async_lock:
                rechecked = self.get(key)
                if rechecked is not None:
                    return rechecked
                plaintext, content_type = await loader()
                self.put(key, plaintext=plaintext, content_type=content_type)
                return plaintext, content_type
        finally:
            with self._lock:
                cur = self._inflight_locks.get(key)
                if cur is not None and cur[1] is async_lock and not async_lock.locked():
                    self._inflight_locks.pop(key, None)

    def invalidate(
        self,
        *,
        user_id: UUID | None = None,
        material_id: UUID | None = None,
        object_key: str | None = None,
    ) -> int:
        with self._lock:
            to_remove = [
                k
                for k in self._entries
                if (user_id is None or k[0] == user_id)
                and (material_id is None or k[1] == material_id)
                and (object_key is None or k[2] == object_key)
            ]
            for k in to_remove:
                removed = self._entries.pop(k, None)
                if removed is not None:
                    self._total_bytes = max(0, self._total_bytes - removed.size_bytes)
            return len(to_remove)

    def clear(self) -> int:
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._total_bytes = 0
            return count


_SHARED_DECRYPTED_MEDIA_CACHE = DecryptedMediaCache()


def get_shared_decrypted_media_cache() -> DecryptedMediaCache:
    return _SHARED_DECRYPTED_MEDIA_CACHE


def invalidate_decrypted_media_cache(
    *,
    user_id: UUID | None = None,
    material_id: UUID | None = None,
    object_key: str | None = None,
) -> int:
    return _SHARED_DECRYPTED_MEDIA_CACHE.invalidate(
        user_id=user_id,
        material_id=material_id,
        object_key=object_key,
    )


def clear_decrypted_media_cache() -> int:
    return _SHARED_DECRYPTED_MEDIA_CACHE.clear()
