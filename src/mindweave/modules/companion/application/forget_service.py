"""Application service for `POST /companion/forget` (True Cryptographic Forget)."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import delete, select

from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import ValidationFailedError
from mindweave.core.idempotency import hash_request_payload
from mindweave.core.logging import get_logger
from mindweave.core.orm import BackgroundJobRow, IdempotencyKeyRow
from mindweave.modules.companion.application.dto import (
    CompanionForgetRequest,
    ForgetReceiptDto,
)
from mindweave.modules.memory.infra.forget_provenance import (
    scrub_forgotten_provenance_in_session,
)
from mindweave.modules.memory.infra.repository import require_person_row
from mindweave.shared.scopes import UserScope
from mindweave.workers.ports import (
    TASK_BUILD_EXPORT_ARCHIVE,
    TASK_SUMMARIZE_THREAD,
    TASK_WRITEBACK_CHAT_FACTS,
)

logger = get_logger(__name__)

_FORGET_CANCEL_TASK_NAMES: tuple[str, ...] = (
    TASK_SUMMARIZE_THREAD,
    TASK_WRITEBACK_CHAT_FACTS,
    TASK_BUILD_EXPORT_ARCHIVE,
)


def _should_cancel_scoped_forget_job(
    job: BackgroundJobRow,
    *,
    target_person_ids: set[str],
) -> bool:
    """Return True if a queued background job must be cancelled for a person-scoped forget."""
    if job.task_name == TASK_BUILD_EXPORT_ARCHIVE:
        return True
    payload = job.payload_json if isinstance(job.payload_json, Mapping) else {}
    raw_pid = payload.get("person_id") or payload.get("personId")
    job_pid = str(raw_pid).strip() if raw_pid is not None else ""
    if not job_pid:
        return True
    return job_pid in target_person_ids


class CompanionForgetService:
    """Executes idempotent True Cryptographic Forget across records, facts, captures, inbox,
    chat, summaries, pages, sparks, profiles, reminders, media blobs, exports & idempotency cache.
    """

    def __init__(self, container: AppContainer) -> None:
        self._container = container

    async def forget(
        self,
        *,
        scope: UserScope,
        req: CompanionForgetRequest,
        idem_key: str,
        route_path: str,
    ) -> ForgetReceiptDto:
        clean_topic = req.topic_query.strip() if req.topic_query else ""
        if not req.record_ids and not req.fact_ids and not clean_topic:
            raise ValidationFailedError(
                "At least one of recordIds, factIds, or topicQuery must be provided."
            )

        req_hash = hash_request_payload(
            {
                "action": "companion_forget",
                "payload": req.model_dump(mode="json", by_alias=True),
            }
        )
        blobs_to_delete: tuple[str, ...] = ()
        has_affected_items = False
        affected_person_ids: tuple[str, ...] = ()
        async with self._container.db.user_session(scope) as session:
            idem_row, hit = await self._container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="POST",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return ForgetReceiptDto.model_validate(hit.response_body)

            if req.person_id is not None:
                await require_person_row(session, scope, req.person_id)

            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            stats = await scrub_forgotten_provenance_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
                record_ids=req.record_ids,
                fact_ids=req.fact_ids,
                topic_query=clean_topic or None,
                scoped_person_id=req.person_id,
                delete_chat_messages=req.delete_chat_messages,
                dry_run=req.dry_run,
                hard_scrub_ciphertexts=True,
                now=now,
            )
            blobs_to_delete = stats.deleted_blob_keys
            has_affected_items = stats.total_affected_count > 0 or bool(stats.deleted_blob_keys)
            affected_person_ids = tuple(str(pid) for pid in stats.affected_person_ids)
            receipt = ForgetReceiptDto(
                dry_run=stats.dry_run,
                scrubbed_record_count=stats.scrubbed_record_count,
                scrubbed_fact_count=stats.scrubbed_fact_count,
                excluded_chat_message_count=stats.excluded_chat_message_count,
                deleted_chat_message_count=stats.deleted_chat_message_count,
                reset_thread_summary_count=stats.reset_thread_summary_count,
                rebuilt_person_page_count=stats.rebuilt_person_page_count,
                rebuilt_circle_page_count=stats.rebuilt_circle_page_count,
                purged_spark_count=stats.purged_spark_count,
                matched_record_ids=list(stats.matched_record_ids),
                matched_fact_ids=list(stats.matched_fact_ids),
                matched_snippets=list(stats.matched_snippets),
            )
            assert idem_row is not None

            # P0-04: NEVER store raw `matchedSnippets` plaintext inside `idempotency_keys.response_body`!
            # Purge prior 24h idempotency cache rows only when real forget actually matched targets,
            # preventing 0-match queries from collaterally wiping unrelated idempotency records.
            if not req.dry_run and has_affected_items:
                await session.execute(
                    delete(IdempotencyKeyRow).where(
                        IdempotencyKeyRow.user_id == scope.user_id,
                        IdempotencyKeyRow.id != idem_row.id,
                    )
                )

            sanitized_cached_body = receipt.model_copy(update={"matched_snippets": []}).model_dump(
                mode="json", by_alias=True
            )
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=sanitized_cached_body,
            )

        if not req.dry_run and has_affected_items:
            # Physically remove forgotten media & expired export blobs from object storage;
            # isolate per-blob errors so one transient failure never skips remaining cleanup.
            for object_key in dict.fromkeys(blobs_to_delete):
                try:
                    await self._container.storage.delete_object(object_key=object_key)
                except Exception as exc:
                    logger.warning(
                        "companion_forget_blob_delete_failed",
                        user_id=str(scope.user_id),
                        object_key=object_key,
                        error_type=type(exc).__name__,
                    )

            # Cancel queued background summarize/writeback/export jobs via system_session
            target_person_ids: set[str] | None = (
                {str(req.person_id), *affected_person_ids} if req.person_id is not None else None
            )
            async with self._container.db.system_session() as sys_sess:
                if target_person_ids is None:
                    await sys_sess.execute(
                        delete(BackgroundJobRow).where(
                            BackgroundJobRow.user_id == scope.user_id,
                            BackgroundJobRow.status == "queued",
                            BackgroundJobRow.task_name.in_(_FORGET_CANCEL_TASK_NAMES),
                        )
                    )
                else:
                    queued_jobs = list(
                        (
                            await sys_sess.scalars(
                                select(BackgroundJobRow).where(
                                    BackgroundJobRow.user_id == scope.user_id,
                                    BackgroundJobRow.status == "queued",
                                    BackgroundJobRow.task_name.in_(_FORGET_CANCEL_TASK_NAMES),
                                )
                            )
                        ).all()
                    )
                    job_ids_to_cancel = [
                        job.id
                        for job in queued_jobs
                        if _should_cancel_scoped_forget_job(
                            job,
                            target_person_ids=target_person_ids,
                        )
                    ]
                    if job_ids_to_cancel:
                        await sys_sess.execute(
                            delete(BackgroundJobRow).where(
                                BackgroundJobRow.user_id == scope.user_id,
                                BackgroundJobRow.id.in_(job_ids_to_cancel),
                            )
                        )

        return receipt
