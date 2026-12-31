"""Token-bucket rate limiter and daily AI/voice quota enforcement."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.clock import Clock
from mindweave.core.errors import QuotaExceededError, RateLimitedError
from mindweave.core.orm import CaptureRow, ChatMessageRow
from mindweave.shared.scopes import UserScope

_IDLE_EVICTION_SCAN_LIMIT = 8


def anonymize_rate_limit_subject(raw_subject: str, key: str | bytes) -> str:
    """Compute keyed HMAC-SHA256 zero-PII digest (32 hex chars) for rate-limit keys (Invariant I10)."""
    key_bytes = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    if not key_bytes:
        raise ValueError("Rate-limit subject anonymization requires a non-empty HMAC key")
    cleaned = (raw_subject or "").strip() or "unknown"
    msg = f"mw:rl:subject:v1:{cleaned}".encode()
    return hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()[:32]


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last_refill: float
    capacity: float
    refill_per_second: float


class TokenBucketRateLimiter:
    """Thread-safe O(1) LRU idle-first token-bucket rate limiter keyed by `(scope, route)`."""

    def __init__(self, *, max_buckets: int = 10_000) -> None:
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._max_buckets = max(1, int(max_buckets))

    def _evict_idle_or_lru_unlocked(self, now: float) -> None:
        evict_key: str | None = None
        scanned = 0
        for cand_key, cand_b in self._buckets.items():
            scanned += 1
            refilled = cand_b.tokens + max(0.0, now - cand_b.last_refill) * cand_b.refill_per_second
            if refilled >= cand_b.capacity:
                evict_key = cand_key
                break
            if scanned >= _IDLE_EVICTION_SCAN_LIMIT:
                break
        if evict_key is not None:
            del self._buckets[evict_key]
        elif self._buckets:
            self._buckets.popitem(last=False)

    def check(self, key: str, *, capacity: int, refill_per_second: float) -> None:
        self.check_many(((key, capacity, refill_per_second),))

    def check_many(self, checks: Sequence[tuple[str, int, float]]) -> None:
        """Atomically verify all `(key, capacity, refill_per_second)` buckets before consuming tokens."""
        if not checks:
            return
        now = time.monotonic()
        with self._lock:
            # Phase 1: evaluate effective token counts without deducting any token on failure.
            planned: list[tuple[str, float, float, float]] = []
            pending_deductions: dict[str, float] = {}
            for key, capacity, refill_per_second in checks:
                cap_f = float(max(1, capacity))
                rate_f = max(float(refill_per_second), 0.0001)
                bucket = self._buckets.get(key)
                if bucket is None:
                    base_available = cap_f
                else:
                    elapsed = max(0.0, now - bucket.last_refill)
                    base_available = min(cap_f, bucket.tokens + elapsed * rate_f)
                available = base_available - pending_deductions.get(key, 0.0)
                if available < 1.0:
                    retry_after = max(1, int((1.0 - available) / rate_f))
                    if bucket is not None:
                        bucket.capacity = cap_f
                        bucket.refill_per_second = rate_f
                        bucket.tokens = base_available
                        bucket.last_refill = now
                        self._buckets.move_to_end(key)
                    raise RateLimitedError(
                        "Rate limit exceeded. Please slow down and try again shortly.",
                        extensions={"retryAfterSeconds": retry_after},
                    )
                pending_deductions[key] = pending_deductions.get(key, 0.0) + 1.0
                planned.append((key, cap_f, rate_f, available - 1.0))

            # Phase 2: all checks passed — commit deductions and refresh LRU order.
            for key, cap_f, rate_f, remaining in planned:
                bucket = self._buckets.get(key)
                if bucket is None:
                    if len(self._buckets) >= self._max_buckets:
                        self._evict_idle_or_lru_unlocked(now)
                    self._buckets[key] = _Bucket(
                        tokens=remaining,
                        last_refill=now,
                        capacity=cap_f,
                        refill_per_second=rate_f,
                    )
                else:
                    bucket.capacity = cap_f
                    bucket.refill_per_second = rate_f
                    bucket.tokens = remaining
                    bucket.last_refill = now
                    self._buckets.move_to_end(key)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class QuotaService:
    """Enforces daily chat message and voice duration quotas (Assumptions A-08 / A-09)."""

    def __init__(
        self,
        clock: Clock,
        *,
        daily_chat_quota: int = 100,
        daily_voice_minutes_quota: int = 60,
    ) -> None:
        self._clock = clock
        self._daily_chat_quota = daily_chat_quota
        self._daily_voice_ms_quota = daily_voice_minutes_quota * 60 * 1000

    def _day_bounds_utc(self, tz_name: str) -> tuple[datetime, datetime]:
        tz = ZoneInfo(tz_name)
        local_now = self._clock.now().astimezone(tz)
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_local = start_local + timedelta(days=1)
        return start_local.astimezone(UTC), end_local.astimezone(UTC)

    async def check_chat_quota(
        self, session: AsyncSession, scope: UserScope, *, tz_name: str = "Asia/Shanghai"
    ) -> int:
        start_utc, end_utc = self._day_bounds_utc(tz_name)
        used = await session.scalar(
            select(func.count(ChatMessageRow.id)).where(
                ChatMessageRow.user_id == scope.user_id,
                ChatMessageRow.role == "user",
                ChatMessageRow.created_at >= start_utc,
                ChatMessageRow.created_at < end_utc,
            )
        )
        used_count = int(used or 0)
        if used_count >= self._daily_chat_quota:
            raise QuotaExceededError(
                "Daily companion chat quota reached.",
                extensions={"limit": self._daily_chat_quota, "used": used_count},
            )
        return self._daily_chat_quota - used_count

    async def check_voice_quota(
        self,
        session: AsyncSession,
        scope: UserScope,
        *,
        additional_ms: int = 0,
        tz_name: str = "Asia/Shanghai",
    ) -> int:
        start_utc, end_utc = self._day_bounds_utc(tz_name)
        used = await session.scalar(
            select(func.coalesce(func.sum(CaptureRow.duration_ms), 0)).where(
                CaptureRow.user_id == scope.user_id,
                CaptureRow.source == "voice",
                CaptureRow.created_at >= start_utc,
                CaptureRow.created_at < end_utc,
            )
        )
        used_ms = int(used or 0)
        if used_ms + additional_ms > self._daily_voice_ms_quota:
            raise QuotaExceededError(
                "Daily voice transcription quota reached.",
                extensions={
                    "limitMs": self._daily_voice_ms_quota,
                    "usedMs": used_ms,
                },
            )
        return max(0, self._daily_voice_ms_quota - used_ms)
