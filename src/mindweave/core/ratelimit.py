"""Token-bucket rate limiter and daily AI/voice quota enforcement."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.clock import Clock
from mindweave.core.errors import QuotaExceededError, RateLimitedError
from mindweave.core.orm import CaptureRow, ChatMessageRow
from mindweave.shared.scopes import UserScope


def anonymize_rate_limit_subject(raw_subject: str) -> str:
    """Hash raw IP or external subject into a 24-hex zero-PII bucket digest (Invariant I10)."""
    cleaned = (raw_subject or "").strip() or "unknown"
    return hashlib.blake2b(cleaned.encode("utf-8"), digest_size=12).hexdigest()


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last_refill: float
    capacity: float
    refill_per_second: float


class TokenBucketRateLimiter:
    """Thread-safe LRU token-bucket rate limiter with idle-bucket pruning."""

    def __init__(self, *, max_buckets: int = 10_000) -> None:
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._max_buckets = max(16, max_buckets)

    def _evict_idle_or_lru_unlocked(self, now: float) -> None:
        scanned = 0
        for cand_key, cand_b in list(self._buckets.items()):
            scanned += 1
            refilled = cand_b.tokens + max(0.0, now - cand_b.last_refill) * cand_b.refill_per_second
            if refilled >= cand_b.capacity:
                del self._buckets[cand_key]
                return
            if scanned >= 8:
                break
        self._buckets.popitem(last=False)

    def check(self, key: str, *, capacity: int, refill_per_second: float) -> None:
        now = time.monotonic()
        cap_f = float(max(1, capacity))
        rate_f = max(float(refill_per_second), 0.0001)
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_buckets:
                    self._evict_idle_or_lru_unlocked(now)
                self._buckets[key] = _Bucket(
                    tokens=cap_f - 1.0,
                    last_refill=now,
                    capacity=cap_f,
                    refill_per_second=rate_f,
                )
                return

            self._buckets.move_to_end(key)
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.capacity = cap_f
            bucket.refill_per_second = rate_f
            bucket.tokens = min(cap_f, bucket.tokens + elapsed * rate_f)
            bucket.last_refill = now
            if bucket.tokens < 1.0:
                retry_after = max(1, int((1.0 - bucket.tokens) / rate_f))
                raise RateLimitedError(
                    "Rate limit exceeded. Please slow down and try again shortly.",
                    extensions={"retryAfterSeconds": retry_after},
                )
            bucket.tokens -= 1.0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class PostgresDistributedRateLimiter:
    """Multi-instance PostgreSQL atomic `INSERT ... ON CONFLICT` token-bucket with memory insurance.

    Uses a single atomic PostgreSQL upsert on an UNLOGGED ephemeral bucket table (zero WAL
    amplification, zero PII keys), falling back transparently to `TokenBucketRateLimiter`
    when running offline or without an active PostgreSQL session.
    """

    _DDL_SQL = text(
        """
        CREATE UNLOGGED TABLE IF NOT EXISTS mw_ephemeral_rate_buckets (
            bucket_key VARCHAR(160) PRIMARY KEY,
            tokens DOUBLE PRECISION NOT NULL,
            updated_epoch DOUBLE PRECISION NOT NULL
        )
        """
    )
    _UPSERT_SQL = text(
        """
        INSERT INTO mw_ephemeral_rate_buckets (bucket_key, tokens, updated_epoch)
        VALUES (:bkey, :cap - 1.0, EXTRACT(EPOCH FROM clock_timestamp()))
        ON CONFLICT (bucket_key) DO UPDATE SET
            tokens = CASE
                WHEN LEAST(
                    :cap,
                    mw_ephemeral_rate_buckets.tokens
                    + GREATEST(0.0, EXTRACT(EPOCH FROM clock_timestamp()) - mw_ephemeral_rate_buckets.updated_epoch) * :rate
                ) >= 1.0
                THEN LEAST(
                    :cap,
                    mw_ephemeral_rate_buckets.tokens
                    + GREATEST(0.0, EXTRACT(EPOCH FROM clock_timestamp()) - mw_ephemeral_rate_buckets.updated_epoch) * :rate
                ) - 1.0
                ELSE LEAST(
                    :cap,
                    mw_ephemeral_rate_buckets.tokens
                    + GREATEST(0.0, EXTRACT(EPOCH FROM clock_timestamp()) - mw_ephemeral_rate_buckets.updated_epoch) * :rate
                )
            END,
            updated_epoch = CASE
                WHEN LEAST(
                    :cap,
                    mw_ephemeral_rate_buckets.tokens
                    + GREATEST(0.0, EXTRACT(EPOCH FROM clock_timestamp()) - mw_ephemeral_rate_buckets.updated_epoch) * :rate
                ) >= 1.0
                THEN EXTRACT(EPOCH FROM clock_timestamp())
                ELSE mw_ephemeral_rate_buckets.updated_epoch
            END
        RETURNING
            tokens,
            (updated_epoch = EXTRACT(EPOCH FROM clock_timestamp())) AS admitted
        """
    )

    def __init__(self, fallback: TokenBucketRateLimiter | None = None) -> None:
        self._fallback = fallback or TokenBucketRateLimiter()
        self._schema_ready = False

    async def check_async(
        self,
        session: AsyncSession | None,
        key: str,
        *,
        capacity: int,
        refill_per_second: float,
    ) -> None:
        cap_f = float(max(1, capacity))
        rate_f = max(float(refill_per_second), 0.0001)
        if session is None:
            self._fallback.check(key, capacity=capacity, refill_per_second=rate_f)
            return
        try:
            conn = await session.connection()
            if conn.dialect.name != "postgresql":
                self._fallback.check(key, capacity=capacity, refill_per_second=rate_f)
                return
            if not self._schema_ready:
                await session.execute(self._DDL_SQL)
                self._schema_ready = True
            row = (
                await session.execute(
                    self._UPSERT_SQL,
                    {"bkey": key[:160], "cap": cap_f, "rate": rate_f},
                )
            ).one()
            rem_tokens = float(row[0])
            admitted = bool(row[1])
            if not admitted:
                retry_after = max(1, int((1.0 - rem_tokens) / rate_f))
                raise RateLimitedError(
                    "Rate limit exceeded. Please slow down and try again shortly.",
                    extensions={"retryAfterSeconds": retry_after},
                )
        except RateLimitedError:
            raise
        except Exception:
            self._fallback.check(key, capacity=capacity, refill_per_second=rate_f)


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
        from datetime import timedelta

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
