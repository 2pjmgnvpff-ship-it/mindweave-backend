"""Application service for `POST /companion/forget` (True Cryptographic Forget)."""

from __future__ import annotations

from sqlalchemy import delete

from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import ValidationFailedError
from mindweave.core.idempotency import hash_request_payload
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

_FORGET_CANCEL_TASK_NAMES: tuple[str, ...] = (
    TASK_SUMMARIZE_THREAD,
    TASK_WRITEBACK_CHAT_FACTS,
    TASK_BUILD_EXPORT_ARCHIVE,
)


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
            # Also purge all prior 24h idempotency cache rows for this user on real forget so
            # forgotten captures/materials/facts/chat messages cannot be replayed from cache.
            if not req.dry_run:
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

        if not req.dry_run:
            # Physically remove forgotten media & expired export blobs from object storage
            for object_key in dict.fromkeys(blobs_to_delete):
                await self._container.storage.delete_object(object_key=object_key)

            # Cancel queued background summarize/writeback/export jobs via system_session
            async with self._container.db.system_session() as sys_sess:
                await sys_sess.execute(
                    delete(BackgroundJobRow).where(
                        BackgroundJobRow.user_id == scope.user_id,
                        BackgroundJobRow.status == "queued",
                        BackgroundJobRow.task_name.in_(_FORGET_CANCEL_TASK_NAMES),
                    )
                )

        return receipt
