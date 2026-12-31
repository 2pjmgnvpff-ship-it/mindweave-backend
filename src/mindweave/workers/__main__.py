"""CLI entrypoint for PostgreSQL background worker (`python -m mindweave.workers`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update

from mindweave.core.config import get_settings
from mindweave.core.dependencies import AppContainer
from mindweave.core.logging import configure_logging, get_logger
from mindweave.core.orm import (
    BackgroundJobRow,
    ConsumedReauthJtiRow,
    EmailOtpChallengeRow,
    ExportJobRow,
    FactRow,
    IdempotencyKeyRow,
    InboxItemRow,
    PersonRow,
    RecordRow,
    RefreshTokenRow,
    UserRow,
)
from mindweave.modules.capture.application.service import handle_process_capture_job
from mindweave.modules.companion.application.writeback import register_companion_worker_handlers
from mindweave.modules.data_rights.application.service import build_export_archive
from mindweave.modules.reminders.application.service import scan_and_deliver_due_reminders
from mindweave.shared.enums import (
    ExportStatus,
    FactStatus,
    InboxItemKind,
    InboxItemStatus,
    JobStatus,
    RecordReviewState,
)
from mindweave.shared.scopes import UserScope
from mindweave.wiring import wire_container_services
from mindweave.workers.ports import (
    TASK_BUILD_EXPORT_ARCHIVE,
    TASK_EXPIRE_VENTING_INBOX,
    TASK_PROCESS_CAPTURE,
    TASK_PURGE_SOFT_DELETED,
    TASK_SCAN_DUE_REMINDERS,
)
from mindweave.workers.queue import PostgresJobQueue
from mindweave.workers.runner import ClaimedJob, WorkerRunner
from mindweave.workers.scheduler import PeriodicScheduler

logger = get_logger(__name__)

COMPLETED_JOB_RETENTION_DAYS = 7
_TERMINAL_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.SUCCEEDED.value,
    "cancelled",
    JobStatus.FAILED.value,
    JobStatus.DEAD.value,
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def _default_expire_venting_inbox(container: AppContainer) -> int:
    """Default periodic handler downgrading expired 72h venting-hold items to `note_only`."""
    now = _ensure_utc(container.clock.now())
    async with container.db.system_session() as sys_sess:
        due_items = (
            await sys_sess.execute(
                select(InboxItemRow.id, InboxItemRow.user_id)
                .where(
                    InboxItemRow.status == InboxItemStatus.OPEN.value,
                    InboxItemRow.kind == InboxItemKind.VENTING_HOLD.value,
                    InboxItemRow.expires_at.is_not(None),
                    InboxItemRow.expires_at <= now,
                )
                .limit(100)
            )
        ).all()

    expired_count = 0
    for item_id, user_id in due_items:
        scope = UserScope(user_id=user_id)
        async with container.db.user_session(scope) as session:
            item = await session.scalar(
                select(InboxItemRow)
                .where(
                    InboxItemRow.id == item_id,
                    InboxItemRow.user_id == scope.user_id,
                    InboxItemRow.status == InboxItemStatus.OPEN.value,
                )
                .with_for_update(skip_locked=True)
            )
            if item is None:
                continue
            item.status = InboxItemStatus.EXPIRED.value
            item.resolution_action = "keep_as_note"
            item.resolved_at = now
            if item.record_id is not None:
                await session.execute(
                    update(RecordRow)
                    .where(
                        RecordRow.id == item.record_id,
                        RecordRow.user_id == scope.user_id,
                    )
                    .values(review_state=RecordReviewState.NOTE_ONLY.value, updated_at=now)
                )
            if item.fact_ids:
                await session.execute(
                    update(FactRow)
                    .where(
                        FactRow.id.in_(item.fact_ids),
                        FactRow.user_id == scope.user_id,
                    )
                    .values(status=FactStatus.REJECTED.value, updated_at=now)
                )
            expired_count += 1
    return expired_count


async def _default_purge_soft_deleted(container: AppContainer) -> None:
    """Periodic maintenance purging expired auth/idempotency tables, old jobs, soft-deleted rows & blobs."""
    now = _ensure_utc(container.clock.now())
    cutoff = now - timedelta(days=container.settings.soft_delete_retention_days)
    jobs_cutoff = now - timedelta(days=COMPLETED_JOB_RETENTION_DAYS)
    blob_keys_to_delete: set[str] = set()
    async with container.db.system_session() as sys_sess:
        await sys_sess.execute(delete(IdempotencyKeyRow).where(IdempotencyKeyRow.expires_at <= now))
        await sys_sess.execute(
            delete(EmailOtpChallengeRow).where(EmailOtpChallengeRow.expires_at <= now)
        )
        await sys_sess.execute(
            delete(RefreshTokenRow).where(
                or_(
                    RefreshTokenRow.expires_at <= now,
                    and_(
                        RefreshTokenRow.revoked_at.is_not(None),
                        RefreshTokenRow.revoked_at <= now,
                    ),
                )
            )
        )
        await sys_sess.execute(
            delete(ConsumedReauthJtiRow).where(ConsumedReauthJtiRow.expires_at <= now)
        )
        await sys_sess.execute(
            delete(BackgroundJobRow).where(
                BackgroundJobRow.status.in_(_TERMINAL_JOB_STATUSES),
                BackgroundJobRow.updated_at <= jobs_cutoff,
            )
        )

        expired_exports = (
            await sys_sess.execute(
                select(ExportJobRow.id, ExportJobRow.archive_object_key).where(
                    ExportJobRow.expires_at.is_not(None),
                    ExportJobRow.expires_at <= now,
                    ExportJobRow.archive_object_key.is_not(None),
                )
            )
        ).all()
        if expired_exports:
            expired_export_ids = [row_id for row_id, _ in expired_exports]
            for _, archive_key in expired_exports:
                if archive_key:
                    blob_keys_to_delete.add(archive_key)
            await sys_sess.execute(
                update(ExportJobRow)
                .where(ExportJobRow.id.in_(expired_export_ids))
                .values(
                    archive_object_key=None,
                    download_token_hash=None,
                    status=ExportStatus.EXPIRED.value,
                )
            )

        expired_record_keys = (
            await sys_sess.scalars(
                select(RecordRow.media_object_key).where(
                    RecordRow.deleted_at.is_not(None),
                    RecordRow.deleted_at <= cutoff,
                    RecordRow.media_object_key.is_not(None),
                )
            )
        ).all()
        for key in expired_record_keys:
            if key:
                blob_keys_to_delete.add(key)

        expired_persons = (
            await sys_sess.execute(
                select(
                    PersonRow.id,
                    PersonRow.avatar_object_key,
                    PersonRow.main_photo_object_key,
                    PersonRow.sub_photo_object_key,
                    PersonRow.visual_tokens,
                ).where(
                    PersonRow.deleted_at.is_not(None),
                    PersonRow.deleted_at <= cutoff,
                )
            )
        ).all()
        if expired_persons:
            expired_person_ids = [pid for pid, _, _, _, _ in expired_persons]
            for _, avatar_key, main_key, sub_key, visual_tokens in expired_persons:
                for pkey in (avatar_key, main_key, sub_key):
                    if pkey:
                        blob_keys_to_delete.add(pkey)
                if isinstance(visual_tokens, dict):
                    silver_vault = visual_tokens.get("_silver_vault")
                    if isinstance(silver_vault, dict):
                        for slot_name in ("avatar", "main", "sub"):
                            vkey = silver_vault.get(slot_name)
                            if isinstance(vkey, str) and vkey:
                                blob_keys_to_delete.add(vkey)
            cascaded_record_keys = (
                await sys_sess.scalars(
                    select(RecordRow.media_object_key).where(
                        RecordRow.person_id.in_(expired_person_ids),
                        RecordRow.media_object_key.is_not(None),
                    )
                )
            ).all()
            for key in cascaded_record_keys:
                if key:
                    blob_keys_to_delete.add(key)

        expired_user_ids = list(
            (
                await sys_sess.scalars(
                    select(UserRow.id).where(
                        UserRow.deleted_at.is_not(None),
                        UserRow.deleted_at <= cutoff,
                    )
                )
            ).all()
        )

        await sys_sess.execute(
            delete(RecordRow).where(
                RecordRow.deleted_at.is_not(None), RecordRow.deleted_at <= cutoff
            )
        )
        await sys_sess.execute(
            delete(PersonRow).where(
                PersonRow.deleted_at.is_not(None), PersonRow.deleted_at <= cutoff
            )
        )
        await sys_sess.execute(
            delete(UserRow).where(UserRow.deleted_at.is_not(None), UserRow.deleted_at <= cutoff)
        )

    for key in sorted(blob_keys_to_delete):
        await container.storage.delete_object(object_key=key)
    for uid in expired_user_ids:
        await container.storage.delete_user_prefix(user_id=uid)


def build_default_worker_runner(
    container: AppContainer,
    *,
    batch_size: int = 10,
    lease_seconds: int = 120,
    enable_scheduler: bool = True,
) -> WorkerRunner:
    """Create a `WorkerRunner` wired with all domain task handlers and `PeriodicScheduler`."""
    wire_container_services(container)
    queue = container.extras["job_queue"]
    scheduler = (
        PeriodicScheduler(container.db, queue, clock=container.clock) if enable_scheduler else None
    )
    runner = WorkerRunner(
        container.db,
        clock=container.clock,
        batch_size=batch_size,
        lease_seconds=lease_seconds,
        scheduler=scheduler,
    )

    async def _handle_scan_due(job: ClaimedJob) -> None:
        batch_limit = int(job.payload.get("batch_limit", 100))
        await scan_and_deliver_due_reminders(container, batch_limit=batch_limit)

    async def _handle_expire_venting(_job: ClaimedJob) -> None:
        await _default_expire_venting_inbox(container)

    async def _handle_purge_deleted(_job: ClaimedJob) -> None:
        await _default_purge_soft_deleted(container)

    async def _handle_process_capture(job: ClaimedJob) -> None:
        await handle_process_capture_job(container, job)

    async def _handle_build_export(job: ClaimedJob) -> None:
        await build_export_archive(container, job=job)

    runner.register_handler(TASK_SCAN_DUE_REMINDERS, _handle_scan_due)
    runner.register_handler(TASK_EXPIRE_VENTING_INBOX, _handle_expire_venting)
    runner.register_handler(TASK_PURGE_SOFT_DELETED, _handle_purge_deleted)
    runner.register_handler(TASK_PROCESS_CAPTURE, _handle_process_capture)
    runner.register_handler(TASK_BUILD_EXPORT_ARCHIVE, _handle_build_export)
    register_companion_worker_handlers(runner, container)
    return runner


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mindweave.workers",
        description="MindWeave PostgreSQL background job worker & periodic scheduler",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Tick periodic scheduler once, drain due jobs, and exit",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Initial idle poll interval in seconds (default: 1.0)",
    )
    parser.add_argument(
        "--max-idle-poll-interval",
        type=float,
        default=15.0,
        help="Maximum adaptive idle poll interval in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Max background jobs claimed per poll batch (default: 10)",
    )
    parser.add_argument(
        "--lease-seconds",
        type=int,
        default=120,
        help="Row lease timeout in seconds for claimed jobs (default: 120)",
    )
    return parser.parse_args(argv)


_WORKER_HEALTH_BODY = b'{"status":"ready","worker":"ok"}'
_WORKER_NOT_FOUND_BODY = b'{"status":"not_found"}'


def _resolve_worker_health_port() -> int | None:
    raw = (os.environ.get("MINDWEAVE_WORKER_HEALTH_PORT") or os.environ.get("PORT") or "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        logger.warning("worker.invalid_health_port", raw_port=raw)
        return None
    if 1 <= port <= 65535:
        return port
    logger.warning("worker.out_of_range_health_port", port=port)
    return None


async def start_worker_health_server(
    port: int,
    *,
    host: str = "0.0.0.0",  # noqa: S104
) -> asyncio.Server:
    """Start a lightweight non-blocking HTTP/1.1 health probe responder for Cloud Run workers."""

    async def _handle_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            except TimeoutError:
                return
            if not request_line:
                return
            # Drain remaining HTTP headers cleanly (bounded) before responding.
            for _ in range(64):
                try:
                    header_line = await asyncio.wait_for(reader.readline(), timeout=1.0)
                except TimeoutError:
                    break
                if not header_line or header_line in (b"\r\n", b"\n"):
                    break

            parts = request_line.decode("latin-1", errors="replace").strip().split()
            method = parts[0].upper() if len(parts) >= 1 else ""
            raw_path = parts[1] if len(parts) >= 2 else "/"
            path = raw_path.split("?", 1)[0]

            if method in ("GET", "HEAD") and path in ("/readyz", "/healthz"):
                body = _WORKER_HEALTH_BODY
                status_line = "HTTP/1.1 200 OK"
            else:
                body = _WORKER_NOT_FOUND_BODY
                status_line = "HTTP/1.1 404 Not Found"

            headers = (
                f"{status_line}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n"
                f"\r\n"
            ).encode("ascii")
            writer.write(headers)
            if method != "HEAD":
                writer.write(body)
            await writer.drain()
        except OSError as exc:
            logger.debug("worker.health_probe_io_error", error_type=type(exc).__name__)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError as exc:
                logger.debug("worker.health_probe_close_error", error_type=type(exc).__name__)

    return await asyncio.start_server(_handle_client, host=host, port=port)


async def async_main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(
        json_logs=settings.environment != "dev",
        level=logging.DEBUG if settings.debug else logging.INFO,
    )
    container = AppContainer.build(settings)
    health_server: asyncio.Server | None = None
    try:
        runner = build_default_worker_runner(
            container,
            batch_size=args.batch_size,
            lease_seconds=args.lease_seconds,
            enable_scheduler=True,
        )
        if args.once:
            scheduler = PeriodicScheduler(
                container.db,
                PostgresJobQueue(clock=container.clock),
                clock=container.clock,
            )
            await scheduler.tick()
            processed = await runner.drain()
            logger.info("worker.once_completed", processed_jobs=processed)
            return 0

        health_port = _resolve_worker_health_port()
        if health_port is not None:
            health_server = await start_worker_health_server(health_port)
            logger.info("worker.health_server_started", port=health_port)

        await runner.run_forever(
            poll_interval=args.poll_interval,
            max_idle_poll_interval=max(args.poll_interval, args.max_idle_poll_interval),
            install_signal_handlers=True,
        )
        return 0
    finally:
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        aclose_storage = getattr(container.storage, "aclose", None)
        if callable(aclose_storage):
            await aclose_storage()
        await container.db.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(asyncio.run(async_main(argv)))


if __name__ == "__main__":
    main()
