"""Deterministic time-bucket periodic scheduler preventing duplicate cron jobs across workers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.clock import Clock, SystemClock
from mindweave.core.db import DatabaseManager
from mindweave.workers.ports import (
    TASK_EXPIRE_VENTING_INBOX,
    TASK_PURGE_SOFT_DELETED,
    TASK_SCAN_DUE_REMINDERS,
    JobQueuePort,
)
from mindweave.workers.queue import PostgresJobQueue


@dataclass(frozen=True, slots=True)
class PeriodicTaskSpec:
    """Configuration for a recurring maintenance task enqueued on deterministic time buckets."""

    task_name: str
    interval_seconds: int
    payload: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.interval_seconds < 1:
            raise ValueError("interval_seconds must be >= 1")
        if not self.task_name.strip():
            raise ValueError("task_name must not be empty")


DEFAULT_PERIODIC_TASKS: tuple[PeriodicTaskSpec, ...] = (
    PeriodicTaskSpec(task_name=TASK_SCAN_DUE_REMINDERS, interval_seconds=60),
    PeriodicTaskSpec(task_name=TASK_EXPIRE_VENTING_INBOX, interval_seconds=15 * 60),
    PeriodicTaskSpec(task_name=TASK_PURGE_SOFT_DELETED, interval_seconds=24 * 60 * 60),
)


def build_cron_idempotency_key(task_name: str, now: datetime, interval_seconds: int) -> str:
    """Compute deterministic bucketed idempotency key (e.g. `cron:reminders.scan_due:29905122`)."""
    if interval_seconds < 1:
        raise ValueError("interval_seconds must be >= 1")
    utc_now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    bucket = int(utc_now.timestamp()) // interval_seconds
    return f"cron:{task_name}:{bucket}"


class PeriodicScheduler:
    """Enqueues due periodic maintenance tasks using bucketed `idempotency_key` deduplication."""

    def __init__(
        self,
        db: DatabaseManager,
        queue: JobQueuePort | None = None,
        *,
        clock: Clock | None = None,
        tasks: Sequence[PeriodicTaskSpec] = DEFAULT_PERIODIC_TASKS,
    ) -> None:
        self._db = db
        self._clock: Clock = clock or SystemClock()
        self._queue: JobQueuePort = queue or PostgresJobQueue(clock=self._clock)
        self._tasks: tuple[PeriodicTaskSpec, ...] = tuple(tasks)
        # In-memory cache of last committed `(idempotency_key, job_id)` per task name (MW-035).
        # Avoids opening write transactions on every poll tick when time buckets have not advanced.
        self._last_enqueued: dict[str, tuple[str, UUID]] = {}

    @property
    def tasks(self) -> tuple[PeriodicTaskSpec, ...]:
        return self._tasks

    def clear_cache(self) -> None:
        """Reset the in-memory bucket cache (useful for deterministic tests)."""
        self._last_enqueued.clear()

    async def tick(self, session: AsyncSession | None = None) -> list[UUID]:
        """Enqueue due periodic tasks for the current time bucket; skips DB I/O when unchanged."""
        now = self._clock.now()
        utc_now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)

        resolved_ids: list[UUID | None] = [None] * len(self._tasks)
        pending: list[tuple[int, PeriodicTaskSpec, str]] = []
        for idx, spec in enumerate(self._tasks):
            idem_key = build_cron_idempotency_key(
                spec.task_name,
                utc_now,
                spec.interval_seconds,
            )
            cached = self._last_enqueued.get(spec.task_name)
            if cached is not None and cached[0] == idem_key:
                resolved_ids[idx] = cached[1]
            else:
                pending.append((idx, spec, idem_key))

        if not pending:
            return [job_id for job_id in resolved_ids if job_id is not None]

        if session is not None:
            newly_enqueued = await self._enqueue_pending(session, utc_now=utc_now, pending=pending)
        else:
            async with self._db.system_session() as sys_sess:
                newly_enqueued = await self._enqueue_pending(
                    sys_sess, utc_now=utc_now, pending=pending
                )

        # Only update the in-memory cache after the DB transaction has committed cleanly.
        for idx, spec, idem_key, job_id in newly_enqueued:
            self._last_enqueued[spec.task_name] = (idem_key, job_id)
            resolved_ids[idx] = job_id

        return [job_id for job_id in resolved_ids if job_id is not None]

    async def _enqueue_pending(
        self,
        session: AsyncSession,
        *,
        utc_now: datetime,
        pending: list[tuple[int, PeriodicTaskSpec, str]],
    ) -> list[tuple[int, PeriodicTaskSpec, str, UUID]]:
        results: list[tuple[int, PeriodicTaskSpec, str, UUID]] = []
        for idx, spec, idem_key in pending:
            job_id = await self._queue.enqueue(
                session,
                task_name=spec.task_name,
                payload=dict(spec.payload),
                run_at=utc_now,
                idempotency_key=idem_key,
                max_attempts=spec.max_attempts,
            )
            results.append((idx, spec, idem_key, job_id))
        return results
