"""Application service for `POST /companion/forget` (True Cryptographic Forget)."""

from __future__ import annotations

from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import ValidationFailedError
from mindweave.core.idempotency import hash_request_payload
from mindweave.modules.companion.application.dto import (
    CompanionForgetRequest,
    ForgetReceiptDto,
)
from mindweave.modules.memory.infra.forget_provenance import (
    scrub_forgotten_provenance_in_session,
)
from mindweave.modules.memory.infra.repository import require_person_row
from mindweave.shared.scopes import UserScope


class CompanionForgetService:
    """Executes idempotent True Cryptographic Forget across records, facts, chat, summaries, pages & sparks."""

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
                now=now,
            )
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
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=receipt.model_dump(mode="json", by_alias=True),
            )
            return receipt
