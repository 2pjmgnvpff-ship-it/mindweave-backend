"""Application service for Materials (`RecordRow`), Facts (`FactRow`), and Pending Inbox (`InboxItemRow`)."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.ai.schemas.contracts import ReminderRecurrenceLiteral
from mindweave.core.crypto import EnvelopeCipher, normalize_alias_for_index
from mindweave.core.dependencies import AppContainer
from mindweave.core.dto import CursorPage, strip_forbidden_dev_jargon
from mindweave.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationFailedError,
    VersionMismatchError,
)
from mindweave.core.idempotency import IdempotencyHit, hash_request_payload
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    FactRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    ReminderRow,
)
from mindweave.core.security import TokenService
from mindweave.modules.capture.domain.highlighter import (
    build_natural_slip_tag,
    format_duration_mmss,
)
from mindweave.modules.capture.domain.routing import is_descriptive_non_name_phrase
from mindweave.modules.memory.application.dto import (
    FactCreateRequest,
    FactDto,
    FactPatchRequest,
    InboxCandidatePersonDto,
    InboxItemDto,
    InboxResolveRequest,
    InboxResolveResponse,
    MaterialCreateRequest,
    MaterialDto,
    MaterialPatchRequest,
)
from mindweave.modules.memory.domain.consolidation import BiTemporalConsolidationPatch
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemorySlice,
    EphemeralHybridRetriever,
    RankedMemorySlice,
)
from mindweave.modules.memory.domain.inbox_policy import (
    InboxDomainError,
    InboxResolutionInput,
    validate_inbox_resolution,
)
from mindweave.modules.memory.domain.peer_representation import PeerRepresentationCard
from mindweave.modules.memory.domain.profile_slots import ProfileSlotEntry
from mindweave.modules.memory.infra.forget_provenance import (
    scrub_forgotten_provenance_in_session,
)
from mindweave.modules.memory.infra.image_sanitizer import validate_and_strip_image_exif
from mindweave.modules.memory.infra.media_cache import (
    get_shared_decrypted_media_cache,
    invalidate_decrypted_media_cache,
)
from mindweave.modules.memory.infra.reminders_helper import (
    cancel_reminders_for_facts,
    upsert_reminder_for_fact,
)
from mindweave.modules.memory.infra.repository import (
    apply_bitemporal_supersession_for_fact,
    apply_created_cursor_filter,
    apply_semantic_consolidation_for_fact,
    build_created_cursor,
    create_person_with_primary_alias,
    decrypt_fact_content,
    decrypt_inbox_payload,
    decrypt_person_display_name,
    decrypt_person_role_tag,
    decrypt_record_card_meta,
    decrypt_record_fields,
    get_user_timezone,
    load_encrypted_peer_card,
    load_person_profile_slot_entries,
    merge_provisional_person_into_target,
    next_rank_for_tier,
    require_person_row,
    sanitize_card_meta,
    save_encrypted_peer_card,
    sync_capture_status_after_inbox_resolution,
)
from mindweave.modules.people.domain.copy_policy import derive_monogram
from mindweave.modules.people.domain.dispute_ledger import (
    DOCUMENTARY_EVIDENCE_KINDS,
    is_documentary_evidence_card_meta,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    CreatedBy,
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    InboxResolutionAction,
    PendingReason,
    PersonState,
    Polarity,
    RecordKind,
    RecordReviewState,
    ReminderStatus,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.scopes import UserScope


def _local_today(now: datetime, tz_name: str) -> date:
    """Resolve user-local calendar date safely from a timezone-aware UTC timestamp."""
    try:
        return now.astimezone(ZoneInfo(tz_name)).date()
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return now.astimezone(ZoneInfo("Asia/Shanghai")).date()


def record_row_to_dto(
    cipher: EnvelopeCipher,
    dek: bytes,
    row: RecordRow,
    *,
    tokens: TokenService | None = None,
    now: datetime | None = None,
    mask_person_id: bool = False,
) -> MaterialDto:
    title, body, snippet = decrypt_record_fields(cipher, dek, row)
    card_meta = decrypt_record_card_meta(cipher, dek, row)
    has_media = bool(row.media_object_key)
    kind_enum = RecordKind(row.kind)
    media_url: str | None = None
    if has_media:
        raw_path = f"/v1/materials/{row.id}/media"
        media_url = (
            tokens.sign_media_path(raw_path, user_id=row.user_id, now=now)
            if tokens is not None
            else raw_path
        )
    return MaterialDto(
        id=row.id,
        person_id=None if mask_person_id else row.person_id,
        capture_id=row.capture_id,
        kind=kind_enum,
        type=kind_enum,
        title=title,
        body=body,
        snippet=snippet,
        has_media=has_media,
        media_url=media_url,
        dur=format_duration_mmss(row.audio_duration_ms)
        if row.audio_duration_ms is not None
        else None,
        audio_duration_ms=row.audio_duration_ms,
        stamp_code=row.stamp_code,
        happened_on=row.happened_on,
        pinned=row.pinned,
        is_favorite=row.is_favorite,
        card_meta=card_meta,
        review_state=RecordReviewState(row.review_state),
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def fact_row_to_dto(
    cipher: EnvelopeCipher,
    dek: bytes,
    row: FactRow,
) -> FactDto:
    content = decrypt_fact_content(cipher, dek, row)
    return FactDto(
        id=row.id,
        person_id=row.person_id,
        record_id=row.record_id,
        capture_id=row.capture_id,
        type=FactType(row.type),
        polarity=Polarity(row.polarity),
        time_status=TimeStatus(row.time_status),
        source_speaker=SourceSpeaker(row.source_speaker),
        content=content,
        trigger_date=row.trigger_date,
        is_lunar=row.is_lunar,
        lunar_month=row.lunar_month,
        lunar_day=row.lunar_day,
        lunar_is_leap_month=row.lunar_is_leap_month,
        status=FactStatus(row.status),
        pending_reason=PendingReason(row.pending_reason) if row.pending_reason else None,
        confidence=row.confidence,
        created_by=CreatedBy(row.created_by),
        valid_at=row.valid_at,
        invalid_at=row.invalid_at,
        superseded_by_id=row.superseded_by_id,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _load_material_owner_or_404(
    session: AsyncSession,
    *,
    scope: UserScope,
    person_id: UUID,
    not_found_msg: str = "Material not found",
) -> PersonRow:
    person = await session.scalar(
        select(PersonRow).where(
            PersonRow.id == person_id,
            PersonRow.user_id == scope.user_id,
        )
    )
    if person is None or person.deleted_at is not None:
        raise NotFoundError(not_found_msg)
    return person


async def _get_or_create_unassigned_placeholder(
    session: AsyncSession,
    *,
    scope: UserScope,
    dek: bytes,
    cipher: EnvelopeCipher,
    now: datetime,
) -> PersonRow:
    existing = await session.scalar(
        select(PersonRow).where(
            PersonRow.user_id == scope.user_id,
            PersonRow.slug == UNASSIGNED_PERSON_SLUG,
            PersonRow.deleted_at.is_(None),
        )
    )
    if existing is not None:
        return existing
    return await create_person_with_primary_alias(
        session,
        scope=scope,
        dek=dek,
        cipher=cipher,
        display_name="待归档",
        tier=Tier.CRYSTAL,
        state=PersonState.PROVISIONAL,
        now=now,
        slug=UNASSIGNED_PERSON_SLUG,
    )


async def _cleanup_unassigned_placeholder_if_empty(
    session: AsyncSession,
    *,
    scope: UserScope,
    person_id: UUID | None,
    now: Any,
) -> None:
    if person_id is None:
        return
    person = await session.scalar(
        select(PersonRow).where(
            PersonRow.id == person_id,
            PersonRow.user_id == scope.user_id,
            PersonRow.slug == UNASSIGNED_PERSON_SLUG,
            PersonRow.deleted_at.is_(None),
        )
    )
    if person is None:
        return
    remaining = await session.scalar(
        select(func.count(RecordRow.id)).where(
            RecordRow.user_id == scope.user_id,
            RecordRow.person_id == person.id,
            RecordRow.deleted_at.is_(None),
        )
    )
    if int(remaining or 0) == 0:
        person.state = PersonState.ARCHIVED.value
        person.archived_at = now
        person.deleted_at = now
        person.updated_at = now
        await session.flush()


async def _cleanup_provisional_person_if_empty(
    session: AsyncSession,
    *,
    scope: UserScope,
    person: PersonRow | None,
    now: Any,
) -> None:
    if (
        person is None
        or person.deleted_at is not None
        or person.state != PersonState.PROVISIONAL.value
        or person.slug == UNASSIGNED_PERSON_SLUG
    ):
        return
    rem_rec_count = await session.scalar(
        select(func.count(RecordRow.id)).where(
            RecordRow.user_id == scope.user_id,
            RecordRow.person_id == person.id,
            RecordRow.deleted_at.is_(None),
        )
    )
    rem_fact_count = await session.scalar(
        select(func.count(FactRow.id)).where(
            FactRow.user_id == scope.user_id,
            FactRow.person_id == person.id,
            FactRow.status != FactStatus.REJECTED.value,
            FactRow.invalid_at.is_(None),
        )
    )
    if int(rem_rec_count or 0) == 0 and int(rem_fact_count or 0) == 0:
        person.state = PersonState.ARCHIVED.value
        person.archived_at = now
        person.deleted_at = now
        person.updated_at = now
        await session.flush()


@dataclass(slots=True)
class MemoryService:
    container: AppContainer

    # =========================================================================
    # Materials (RecordRow)
    # =========================================================================

    async def list_person_materials(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        cursor: str | None = None,
        limit: int = 20,
        include_held: bool = False,
        kind: RecordKind | None = None,
        query: str | None = None,
    ) -> CursorPage[MaterialDto]:
        async with self.container.db.user_session(scope) as session:
            person = await require_person_row(session, scope, person_id)
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            is_silver = Tier.from_any(person.tier) is Tier.SILVER

            stmt = select(RecordRow).where(
                RecordRow.user_id == scope.user_id,
                RecordRow.person_id == person_id,
                RecordRow.deleted_at.is_(None),
            )
            if not include_held:
                stmt = stmt.where(RecordRow.review_state != RecordReviewState.HELD.value)
            if kind is not None:
                stmt = stmt.where(RecordRow.kind == kind.value)

            stmt = apply_created_cursor_filter(stmt, RecordRow, cursor)
            stmt = stmt.order_by(RecordRow.created_at.desc(), RecordRow.id.desc())

            cleaned_q = (query or "").strip().lower()
            if not cleaned_q:
                rows = list((await session.scalars(stmt.limit(limit + 1))).all())
                has_more = len(rows) > limit
                page_rows = rows[:limit]
                next_cursor = (
                    build_created_cursor(page_rows[-1].created_at, page_rows[-1].id)
                    if has_more and page_rows
                    else None
                )
                items = []
                for r in page_rows:
                    dto = record_row_to_dto(
                        self.container.cipher,
                        dek,
                        r,
                        tokens=self.container.tokens,
                        now=now,
                    )
                    if (
                        is_silver
                        and dto.kind is RecordKind.PHOTO
                        and not is_documentary_evidence_card_meta(dto.card_meta)
                    ):
                        dto = dto.model_copy(update={"has_media": False, "media_url": None})
                    items.append(dto)
                return CursorPage(items=items, next_cursor=next_cursor, has_more=has_more)

            # Decrypted substring filter for Spotlight / history search (MW-078)
            all_rows = list((await session.scalars(stmt)).all())
            matched_rows: list[tuple[RecordRow, MaterialDto]] = []
            for r in all_rows:
                dto = record_row_to_dto(
                    self.container.cipher,
                    dek,
                    r,
                    tokens=self.container.tokens,
                    now=now,
                )
                if (
                    is_silver
                    and dto.kind is RecordKind.PHOTO
                    and not is_documentary_evidence_card_meta(dto.card_meta)
                ):
                    dto = dto.model_copy(update={"has_media": False, "media_url": None})
                haystack = f"{dto.title}\n{dto.body}\n{dto.snippet}\n{dto.stamp_code or ''}".lower()
                if cleaned_q in haystack:
                    matched_rows.append((r, dto))
                    if len(matched_rows) > limit:
                        break

            has_more = len(matched_rows) > limit
            page_pairs = matched_rows[:limit]
            next_cursor = (
                build_created_cursor(page_pairs[-1][0].created_at, page_pairs[-1][0].id)
                if has_more and page_pairs
                else None
            )
            return CursorPage(
                items=[dto for _, dto in page_pairs],
                next_cursor=next_cursor,
                has_more=has_more,
            )

    async def create_material(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        req: MaterialCreateRequest,
        photo_bytes: bytes | None,
        idem_key: str,
        route_path: str,
    ) -> tuple[MaterialDto | None, IdempotencyHit | None]:
        max_img_bytes = self.container.settings.max_image_bytes
        raw_photo = photo_bytes
        if raw_photo is None and req.photo_base64:
            max_b64_len = ((max_img_bytes + 2) // 3) * 4 + 64
            if len(req.photo_base64) > max_b64_len:
                raise PayloadTooLargeError(
                    f"Image file size exceeds maximum allowed ({max_img_bytes} bytes)."
                )
            try:
                raw_photo = base64.b64decode(req.photo_base64, validate=True)
            except Exception as exc:
                raise ValidationFailedError("Invalid base64 photo payload") from exc

        if raw_photo is not None and len(raw_photo) > max_img_bytes:
            raise PayloadTooLargeError(
                f"Image file size ({len(raw_photo)} bytes) exceeds maximum allowed ({max_img_bytes} bytes)."
            )

        req_hash = hash_request_payload(
            {
                "personId": str(person_id),
                "body": req.model_dump(mode="json", exclude={"photo_base64"}),
                "hasPhoto": raw_photo is not None,
                "photoLen": len(raw_photo) if raw_photo is not None else 0,
            }
        )

        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="POST",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            person = await require_person_row(session, scope, person_id)
            is_evidence = bool(
                req.is_evidence
                or (req.record_kind and req.record_kind.strip().lower() == "evidence")
                or (
                    req.evidence_kind
                    and req.evidence_kind.strip().lower() in DOCUMENTARY_EVIDENCE_KINDS
                )
                or is_documentary_evidence_card_meta(req.card_meta)
            )
            if (
                Tier.from_any(person.tier) is Tier.SILVER
                and (req.kind is RecordKind.PHOTO or raw_photo is not None)
                and not is_evidence
            ):
                raise ValidationFailedError(
                    "银箭人物遵循零照片隐私护盾，不可上传留影相片或图片附件。",
                    error_code="silver_tier_photo_forbidden",
                    extensions={"field": "kind"},
                )

            sanitized = None
            if raw_photo is not None:
                sanitized = validate_and_strip_image_exif(raw_photo, max_bytes=max_img_bytes)

            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            rec_id = req.id or new_id()

            existing_rec = await session.get(RecordRow, rec_id)
            if existing_rec is not None:
                raise ConflictError("Material ID already exists")

            effective_kind: RecordKind
            if is_evidence:
                effective_kind = RecordKind.NOTE if req.kind is RecordKind.PHOTO else req.kind
            else:
                effective_kind = RecordKind.PHOTO if sanitized is not None else req.kind

            object_key: str | None = None
            if sanitized is not None:
                ext_prefix = "evidence" if is_evidence else "photo"
                object_key = (
                    f"{scope.user_id}/materials/{rec_id}/{ext_prefix}.{sanitized.extension}"
                )
                await self.container.storage.put_encrypted(
                    user_id=scope.user_id,
                    dek=dek,
                    object_key=object_key,
                    plaintext=sanitized.clean_bytes,
                    content_type=sanitized.mime_type,
                )

            clean_title = strip_forbidden_dev_jargon(req.title) or "随手手札"
            clean_body = strip_forbidden_dev_jargon(req.body)
            clean_snippet = strip_forbidden_dev_jargon(req.snippet or clean_body[:60])

            merged_meta: dict[str, Any] = {}
            if sanitized is not None and sanitized.chroma is not None and not is_evidence:
                merged_meta.update(sanitized.chroma.to_card_meta_dict())
            if req.card_meta:
                merged_meta.update(sanitize_card_meta(req.card_meta))
            if is_evidence:
                resolved_ev_kind = (
                    (req.evidence_kind or "").strip()
                    or str(merged_meta.get("evidenceKind") or "").strip()
                    or "transfer_receipt"
                )
                merged_meta["isEvidence"] = True
                merged_meta["recordKind"] = "evidence"
                merged_meta["evidenceKind"] = strip_forbidden_dev_jargon(resolved_ev_kind)[:64]
                merged_meta.setdefault(
                    "evidenceIngestedAt",
                    now.astimezone(UTC).isoformat(),
                )
                if raw_photo is not None and sanitized is not None:
                    merged_meta["evidenceSha256"] = hashlib.sha256(raw_photo).hexdigest()
                    merged_meta["evidenceMimeType"] = sanitized.mime_type
                    merged_meta["evidenceWidth"] = sanitized.width
                    merged_meta["evidenceHeight"] = sanitized.height

            card_meta_enc = (
                self.container.cipher.encrypt_json(
                    dek,
                    merged_meta,
                    user_id=scope.user_id,
                    table="records",
                    column="card_meta_enc",
                    row_id=rec_id,
                )
                if merged_meta
                else None
            )

            effective_happened_on = (
                req.happened_on
                if req.happened_on is not None
                else _local_today(now, await get_user_timezone(session, scope))
            )
            row = RecordRow(
                id=rec_id,
                user_id=scope.user_id,
                person_id=person_id,
                capture_id=None,
                kind=effective_kind.value,
                title_enc=self.container.cipher.encrypt_str(
                    dek,
                    clean_title,
                    user_id=scope.user_id,
                    table="records",
                    column="title_enc",
                    row_id=rec_id,
                ),
                body_enc=self.container.cipher.encrypt_str(
                    dek,
                    clean_body,
                    user_id=scope.user_id,
                    table="records",
                    column="body_enc",
                    row_id=rec_id,
                ),
                snippet_enc=self.container.cipher.encrypt_str(
                    dek,
                    clean_snippet,
                    user_id=scope.user_id,
                    table="records",
                    column="snippet_enc",
                    row_id=rec_id,
                ),
                card_meta_enc=card_meta_enc,
                media_object_key=object_key,
                stamp_code=req.stamp_code,
                happened_on=effective_happened_on,
                pinned=req.pinned,
                is_favorite=req.is_favorite,
                review_state=RecordReviewState.NORMAL.value,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.flush()

            dto = record_row_to_dto(
                self.container.cipher,
                dek,
                row,
                tokens=self.container.tokens,
                now=now,
            )
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=201,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto, None

    async def get_material(self, *, scope: UserScope, material_id: UUID) -> MaterialDto:
        async with self.container.db.user_session(scope) as session:
            row = await session.scalar(
                select(RecordRow).where(
                    RecordRow.id == material_id,
                    RecordRow.user_id == scope.user_id,
                    RecordRow.deleted_at.is_(None),
                )
            )
            if row is None:
                raise NotFoundError("Material not found")
            owner = await _load_material_owner_or_404(session, scope=scope, person_id=row.person_id)
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            dto = record_row_to_dto(
                self.container.cipher,
                dek,
                row,
                tokens=self.container.tokens,
                now=now,
                mask_person_id=(owner.slug == UNASSIGNED_PERSON_SLUG),
            )
            if (
                Tier.from_any(owner.tier) is Tier.SILVER
                and dto.kind is RecordKind.PHOTO
                and not is_documentary_evidence_card_meta(dto.card_meta)
            ):
                dto = dto.model_copy(update={"has_media": False, "media_url": None})
            return dto

    async def patch_material(
        self,
        *,
        scope: UserScope,
        material_id: UUID,
        req: MaterialPatchRequest,
        expected_version: int | None,
        idem_key: str,
        route_path: str,
    ) -> tuple[MaterialDto | None, IdempotencyHit | None]:
        req_hash = hash_request_payload(
            {
                "materialId": str(material_id),
                "expectedVersion": expected_version,
                "body": req.model_dump(mode="json", exclude_unset=True),
            }
        )

        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="PATCH",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            row = await session.scalar(
                select(RecordRow)
                .where(
                    RecordRow.id == material_id,
                    RecordRow.user_id == scope.user_id,
                    RecordRow.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Material not found")
            owner = await _load_material_owner_or_404(session, scope=scope, person_id=row.person_id)
            if expected_version is not None and row.version != expected_version:
                raise VersionMismatchError(
                    f"Expected version {expected_version}, current version is {row.version}."
                )

            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            existing_meta = decrypt_record_card_meta(self.container.cipher, dek, row)
            updated_meta = (
                {**existing_meta, **sanitize_card_meta(req.card_meta)}
                if req.card_meta is not None
                else dict(existing_meta)
            )
            meta_dirty = req.card_meta is not None

            # UX-P0-03: Cross-person reassignment (`改归属`) with tenant & Silver Shield guardrails
            previous_owner = owner
            if req.person_id is not None and req.person_id != row.person_id:
                target_owner = await require_person_row(session, scope, req.person_id)
                is_target_silver = Tier.from_any(target_owner.tier) is Tier.SILVER
                is_ev = is_documentary_evidence_card_meta(updated_meta)
                if is_target_silver:
                    has_non_voice_media = bool(
                        row.media_object_key and row.kind != RecordKind.VOICE.value
                    )
                    if (row.kind == RecordKind.PHOTO.value or has_non_voice_media) and not is_ev:
                        raise ValidationFailedError(
                            "银箭人物遵循零照片隐私护盾，不可归入非客观凭证类的留影相片。",
                            error_code="silver_tier_photo_forbidden",
                            extensions={"field": "personId"},
                        )
                    if row.kind == RecordKind.PHOTO.value and is_ev:
                        row.kind = RecordKind.NOTE.value
                    if is_ev:
                        updated_meta["isEvidence"] = True
                        updated_meta.setdefault("recordKind", "evidence")
                        updated_meta.setdefault("evidenceKind", "transfer_receipt")
                        updated_meta.setdefault(
                            "evidenceIngestedAt",
                            now.astimezone(UTC).isoformat(),
                        )
                        if row.media_object_key and not updated_meta.get("evidenceSha256"):
                            try:
                                media_bytes, media_ct = await self.container.storage.get_decrypted(
                                    user_id=scope.user_id,
                                    dek=dek,
                                    object_key=row.media_object_key,
                                )
                                updated_meta["evidenceSha256"] = hashlib.sha256(
                                    media_bytes
                                ).hexdigest()
                                updated_meta.setdefault("evidenceMimeType", media_ct)
                            except NotFoundError:
                                pass
                        meta_dirty = True

                row.person_id = target_owner.id
                if req.review_state is None and row.review_state == RecordReviewState.HELD.value:
                    row.review_state = RecordReviewState.NORMAL.value

                # Move linked facts, reminders, and open inbox items along with the record
                linked_facts = list(
                    (
                        await session.scalars(
                            select(FactRow).where(
                                FactRow.user_id == scope.user_id,
                                FactRow.record_id == row.id,
                            )
                        )
                    ).all()
                )
                moved_fact_ids: list[UUID] = []
                for frow in linked_facts:
                    frow.person_id = target_owner.id
                    frow.updated_at = now
                    frow.version += 1
                    moved_fact_ids.append(frow.id)

                if moved_fact_ids:
                    linked_reminders = list(
                        (
                            await session.scalars(
                                select(ReminderRow).where(
                                    ReminderRow.user_id == scope.user_id,
                                    ReminderRow.fact_id.in_(moved_fact_ids),
                                )
                            )
                        ).all()
                    )
                    for rrow in linked_reminders:
                        rrow.person_id = target_owner.id
                        rrow.updated_at = now
                        rrow.version += 1

                linked_inbox = list(
                    (
                        await session.scalars(
                            select(InboxItemRow).where(
                                InboxItemRow.user_id == scope.user_id,
                                InboxItemRow.record_id == row.id,
                                InboxItemRow.status == InboxItemStatus.OPEN.value,
                            )
                        )
                    ).all()
                )
                for irow in linked_inbox:
                    irow.person_id = target_owner.id

                owner = target_owner

            if req.title is not None:
                clean_title = strip_forbidden_dev_jargon(req.title) or "随手手札"
                row.title_enc = self.container.cipher.encrypt_str(
                    dek,
                    clean_title,
                    user_id=scope.user_id,
                    table="records",
                    column="title_enc",
                    row_id=row.id,
                )
            if req.body is not None:
                clean_body = strip_forbidden_dev_jargon(req.body)
                row.body_enc = self.container.cipher.encrypt_str(
                    dek,
                    clean_body,
                    user_id=scope.user_id,
                    table="records",
                    column="body_enc",
                    row_id=row.id,
                )
                if req.snippet is None:
                    row.snippet_enc = self.container.cipher.encrypt_str(
                        dek,
                        clean_body[:60],
                        user_id=scope.user_id,
                        table="records",
                        column="snippet_enc",
                        row_id=row.id,
                    )
            if req.snippet is not None:
                clean_snippet = strip_forbidden_dev_jargon(req.snippet)
                row.snippet_enc = self.container.cipher.encrypt_str(
                    dek,
                    clean_snippet,
                    user_id=scope.user_id,
                    table="records",
                    column="snippet_enc",
                    row_id=row.id,
                )
            if req.stamp_code is not None:
                row.stamp_code = req.stamp_code
            if req.happened_on is not None:
                row.happened_on = req.happened_on
            if req.pinned is not None:
                row.pinned = req.pinned
            if req.is_favorite is not None:
                row.is_favorite = req.is_favorite
            if meta_dirty:
                row.card_meta_enc = (
                    self.container.cipher.encrypt_json(
                        dek,
                        updated_meta,
                        user_id=scope.user_id,
                        table="records",
                        column="card_meta_enc",
                        row_id=row.id,
                    )
                    if updated_meta
                    else None
                )
            if req.review_state is not None:
                row.review_state = req.review_state.value

            row.version += 1
            row.updated_at = now
            await session.flush()

            if previous_owner.id != owner.id:
                await _cleanup_unassigned_placeholder_if_empty(
                    session,
                    scope=scope,
                    person_id=previous_owner.id,
                    now=now,
                )
                await _cleanup_provisional_person_if_empty(
                    session,
                    scope=scope,
                    person=previous_owner,
                    now=now,
                )

            dto = record_row_to_dto(
                self.container.cipher,
                dek,
                row,
                tokens=self.container.tokens,
                now=now,
                mask_person_id=(owner.slug == UNASSIGNED_PERSON_SLUG),
            )
            if (
                Tier.from_any(owner.tier) is Tier.SILVER
                and dto.kind is RecordKind.PHOTO
                and not is_documentary_evidence_card_meta(dto.card_meta)
            ):
                dto = dto.model_copy(update={"has_media": False, "media_url": None})
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto, None

    async def delete_material(
        self,
        *,
        scope: UserScope,
        material_id: UUID,
        idem_key: str,
        route_path: str,
    ) -> IdempotencyHit | None:
        req_hash = hash_request_payload(
            {"action": "delete_material", "materialId": str(material_id)}
        )
        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="DELETE",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return hit

            row = await session.scalar(
                select(RecordRow)
                .where(
                    RecordRow.id == material_id,
                    RecordRow.user_id == scope.user_id,
                    RecordRow.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Material not found")
            await _load_material_owner_or_404(session, scope=scope, person_id=row.person_id)
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            row.deleted_at = now
            row.updated_at = now
            row.version += 1
            await scrub_forgotten_provenance_in_session(
                session,
                cipher=self.container.cipher,
                dek=dek,
                scope=scope,
                record_ids=[row.id],
                scoped_person_id=row.person_id,
                delete_chat_messages=False,
                dry_run=False,
                hard_scrub_ciphertexts=False,
                now=now,
            )
            await session.flush()
            invalidate_decrypted_media_cache(user_id=scope.user_id, material_id=row.id)
            if row.media_object_key:
                invalidate_decrypted_media_cache(
                    user_id=scope.user_id,
                    object_key=row.media_object_key,
                )

            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=204,
                response_body={"deleted": True},
            )
            return None

    async def get_material_media(
        self,
        *,
        scope: UserScope,
        material_id: UUID,
    ) -> tuple[bytes, str]:
        async with self.container.db.user_session(scope) as session:
            row = await session.scalar(
                select(RecordRow).where(
                    RecordRow.id == material_id,
                    RecordRow.user_id == scope.user_id,
                    RecordRow.deleted_at.is_(None),
                )
            )
            if row is None or not row.media_object_key:
                raise NotFoundError("Material media not found")
            owner = await _load_material_owner_or_404(
                session,
                scope=scope,
                person_id=row.person_id,
                not_found_msg="Material media not found",
            )
            dek = await self.container.load_user_dek(session, scope)
            if Tier.from_any(owner.tier) is Tier.SILVER and row.kind == RecordKind.PHOTO.value:
                card_meta = decrypt_record_card_meta(self.container.cipher, dek, row)
                if not is_documentary_evidence_card_meta(card_meta):
                    raise NotFoundError("Photo media is unavailable for silver-shield persons.")
            object_key = row.media_object_key

        cache_key = (scope.user_id, material_id, object_key)
        return await get_shared_decrypted_media_cache().get_or_load(
            cache_key,
            lambda: self.container.storage.get_decrypted(
                user_id=scope.user_id,
                dek=dek,
                object_key=object_key,
            ),
        )

    # =========================================================================
    # Facts (FactRow)
    # =========================================================================

    async def list_person_facts(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        status: FactStatus | None = None,
        fact_type: FactType | None = None,
        include_invalidated: bool = False,
        cursor: str | None = None,
        limit: int = 50,
        query: str | None = None,
    ) -> CursorPage[FactDto]:
        async with self.container.db.user_session(scope) as session:
            await require_person_row(session, scope, person_id)
            dek = await self.container.load_user_dek(session, scope)

            stmt = select(FactRow).where(
                FactRow.user_id == scope.user_id,
                FactRow.person_id == person_id,
            )
            if status is not None:
                stmt = stmt.where(FactRow.status == status.value)
            if fact_type is not None:
                stmt = stmt.where(FactRow.type == fact_type.value)
            if not include_invalidated and status != FactStatus.REJECTED:
                stmt = stmt.where(FactRow.invalid_at.is_(None))

            stmt = apply_created_cursor_filter(stmt, FactRow, cursor)
            stmt = stmt.order_by(FactRow.created_at.desc(), FactRow.id.desc())

            cleaned_q = (query or "").strip().lower()
            if not cleaned_q:
                rows = list((await session.scalars(stmt.limit(limit + 1))).all())
                has_more = len(rows) > limit
                page_rows = rows[:limit]
                next_cursor = (
                    build_created_cursor(page_rows[-1].created_at, page_rows[-1].id)
                    if has_more and page_rows
                    else None
                )
                items = [fact_row_to_dto(self.container.cipher, dek, r) for r in page_rows]
                return CursorPage(items=items, next_cursor=next_cursor, has_more=has_more)

            all_rows = list((await session.scalars(stmt)).all())
            matched: list[tuple[FactRow, FactDto]] = []
            for r in all_rows:
                dto = fact_row_to_dto(self.container.cipher, dek, r)
                if cleaned_q in dto.content.lower():
                    matched.append((r, dto))
                    if len(matched) > limit:
                        break
            has_more = len(matched) > limit
            page_pairs = matched[:limit]
            next_cursor = (
                build_created_cursor(page_pairs[-1][0].created_at, page_pairs[-1][0].id)
                if has_more and page_pairs
                else None
            )
            return CursorPage(
                items=[dto for _, dto in page_pairs],
                next_cursor=next_cursor,
                has_more=has_more,
            )

    async def create_fact(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        req: FactCreateRequest,
        idem_key: str,
        route_path: str,
    ) -> tuple[FactDto | None, IdempotencyHit | None]:
        req_hash = hash_request_payload(
            {"personId": str(person_id), "body": req.model_dump(mode="json")}
        )
        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="POST",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            await require_person_row(session, scope, person_id)
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            tz_name = await get_user_timezone(session, scope)

            clean_content = strip_forbidden_dev_jargon(req.content)
            if not clean_content:
                raise ValidationFailedError("Fact content cannot be empty")

            record_id = req.record_id
            if record_id is not None:
                linked_rec = await session.scalar(
                    select(RecordRow).where(
                        RecordRow.id == record_id,
                        RecordRow.user_id == scope.user_id,
                        RecordRow.person_id == person_id,
                        RecordRow.deleted_at.is_(None),
                    )
                )
                if linked_rec is None:
                    raise NotFoundError("Referenced material not found for this person")
            else:
                # Ensure every confirmed fact has a verifiable backing RecordRow for Invariant I4 citations
                record_id = new_id()
                slip_title = build_natural_slip_tag("", clean_content)
                session.add(
                    RecordRow(
                        id=record_id,
                        user_id=scope.user_id,
                        person_id=person_id,
                        capture_id=None,
                        kind=RecordKind.NOTE.value,
                        title_enc=self.container.cipher.encrypt_str(
                            dek,
                            slip_title,
                            user_id=scope.user_id,
                            table="records",
                            column="title_enc",
                            row_id=record_id,
                        ),
                        body_enc=self.container.cipher.encrypt_str(
                            dek,
                            clean_content,
                            user_id=scope.user_id,
                            table="records",
                            column="body_enc",
                            row_id=record_id,
                        ),
                        snippet_enc=self.container.cipher.encrypt_str(
                            dek,
                            clean_content[:60],
                            user_id=scope.user_id,
                            table="records",
                            column="snippet_enc",
                            row_id=record_id,
                        ),
                        happened_on=_local_today(now, tz_name),
                        pinned=True,
                        review_state=RecordReviewState.NORMAL.value,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.flush()

            fact_id = req.id or new_id()
            if await session.get(FactRow, fact_id) is not None:
                raise ConflictError("Fact ID already exists")

            fact_row = FactRow(
                id=fact_id,
                user_id=scope.user_id,
                person_id=person_id,
                record_id=record_id,
                capture_id=None,
                type=req.type.value,
                polarity=req.polarity.value,
                time_status=TimeStatus.CURRENT.value,
                source_speaker=SourceSpeaker.NARRATOR.value,
                content_enc=self.container.cipher.encrypt_str(
                    dek,
                    clean_content,
                    user_id=scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=fact_id,
                ),
                trigger_date=req.trigger_date,
                is_lunar=req.is_lunar,
                lunar_month=req.lunar_month,
                lunar_day=req.lunar_day,
                lunar_is_leap_month=req.lunar_is_leap_month,
                status=FactStatus.CONFIRMED.value,
                pending_reason=None,
                confidence=1.0,
                created_by=CreatedBy.USER.value,
                valid_at=now,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(fact_row)
            await session.flush()

            await apply_bitemporal_supersession_for_fact(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
                new_fact=fact_row,
                new_fact_content=clean_content,
                now=now,
                explicit_supersedes_id=req.supersedes_fact_id,
            )

            if req.type in (FactType.DATE, FactType.PROMISE, FactType.EVENT, FactType.WISH):
                await upsert_reminder_for_fact(
                    session,
                    scope=scope,
                    dek=dek,
                    cipher=self.container.cipher,
                    fact=fact_row,
                    fact_content=clean_content,
                    desired_status=ReminderStatus.ACTIVE,
                    now=now,
                    tz_name=tz_name,
                )

            dto = fact_row_to_dto(self.container.cipher, dek, fact_row)
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=201,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto, None

    async def patch_fact(
        self,
        *,
        scope: UserScope,
        fact_id: UUID,
        req: FactPatchRequest,
        expected_version: int | None,
        idem_key: str,
        route_path: str,
    ) -> tuple[FactDto | None, IdempotencyHit | None]:
        if expected_version is None:
            raise BadRequestError("If-Match header is required for optimistic locking")

        req_hash = hash_request_payload(
            {
                "factId": str(fact_id),
                "expectedVersion": expected_version,
                "body": req.model_dump(mode="json", exclude_unset=True),
            }
        )

        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="PATCH",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            row = await session.scalar(
                select(FactRow)
                .where(
                    FactRow.id == fact_id,
                    FactRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Fact not found")
            if row.person_id is not None:
                await require_person_row(session, scope, row.person_id)
            if row.version != expected_version:
                raise VersionMismatchError(
                    f"Expected version {expected_version}, current version is {row.version}."
                )

            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            tz_name = await get_user_timezone(session, scope)

            current_content = decrypt_fact_content(self.container.cipher, dek, row)
            if req.content is not None:
                current_content = strip_forbidden_dev_jargon(req.content)
                row.content_enc = self.container.cipher.encrypt_str(
                    dek,
                    current_content,
                    user_id=scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=row.id,
                )
            if req.type is not None:
                row.type = req.type.value
            if req.polarity is not None:
                row.polarity = req.polarity.value
            if req.time_status is not None:
                row.time_status = req.time_status.value
            if req.trigger_date is not None:
                row.trigger_date = req.trigger_date
            target_is_lunar = req.is_lunar if req.is_lunar is not None else row.is_lunar
            if not target_is_lunar:
                if req.lunar_month is not None or req.lunar_day is not None:
                    raise ValidationFailedError("lunarMonth and lunarDay require isLunar=true")
                if req.lunar_is_leap_month is True:
                    raise ValidationFailedError("lunarIsLeapMonth requires isLunar=true")
                row.is_lunar = False
                row.lunar_month = None
                row.lunar_day = None
                row.lunar_is_leap_month = False
            else:
                row.is_lunar = True
                if req.lunar_month is not None:
                    row.lunar_month = req.lunar_month
                if req.lunar_day is not None:
                    row.lunar_day = req.lunar_day
                if req.lunar_is_leap_month is not None:
                    row.lunar_is_leap_month = req.lunar_is_leap_month
                if row.lunar_month is None or row.lunar_day is None:
                    raise ValidationFailedError(
                        "lunarMonth and lunarDay are required when isLunar is true"
                    )
            if req.status is not None:
                row.status = req.status.value
                if req.status is FactStatus.CONFIRMED:
                    row.pending_reason = None
                    row.invalid_at = None
                elif req.status is FactStatus.REJECTED:
                    row.invalid_at = now

            row.version += 1
            row.updated_at = now
            await session.flush()

            if row.status == FactStatus.CONFIRMED.value and row.person_id is not None:
                await apply_bitemporal_supersession_for_fact(
                    session,
                    scope=scope,
                    dek=dek,
                    cipher=self.container.cipher,
                    new_fact=row,
                    new_fact_content=current_content,
                    now=now,
                )
                if row.type in (
                    FactType.DATE.value,
                    FactType.PROMISE.value,
                    FactType.EVENT.value,
                    FactType.WISH.value,
                ):
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        fact=row,
                        fact_content=current_content,
                        desired_status=ReminderStatus.ACTIVE,
                        now=now,
                        tz_name=tz_name,
                    )
            elif row.status == FactStatus.REJECTED.value:
                await cancel_reminders_for_facts(
                    session,
                    user_id=scope.user_id,
                    fact_ids=[row.id],
                    now=now,
                )

            dto = fact_row_to_dto(self.container.cipher, dek, row)
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto, None

    async def delete_fact(
        self,
        *,
        scope: UserScope,
        fact_id: UUID,
        idem_key: str,
        route_path: str,
    ) -> IdempotencyHit | None:
        req_hash = hash_request_payload({"action": "delete_fact", "factId": str(fact_id)})
        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="DELETE",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return hit

            row = await session.scalar(
                select(FactRow)
                .where(
                    FactRow.id == fact_id,
                    FactRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if row is None:
                raise NotFoundError("Fact not found")
            if row.person_id is not None:
                await require_person_row(session, scope, row.person_id)
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            row.status = FactStatus.REJECTED.value
            row.invalid_at = now
            row.updated_at = now
            row.version += 1
            await cancel_reminders_for_facts(
                session,
                user_id=scope.user_id,
                fact_ids=[row.id],
                now=now,
            )
            await scrub_forgotten_provenance_in_session(
                session,
                cipher=self.container.cipher,
                dek=dek,
                scope=scope,
                fact_ids=[row.id],
                scoped_person_id=row.person_id,
                delete_chat_messages=False,
                dry_run=False,
                hard_scrub_ciphertexts=False,
                now=now,
            )
            await session.flush()

            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=204,
                response_body={"deleted": True},
            )
            return None

    # =========================================================================
    # Pending Inbox (InboxItemRow)
    # =========================================================================

    async def _hydrate_inbox_items(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        rows: list[InboxItemRow],
    ) -> list[InboxItemDto]:
        if not rows:
            return []

        all_person_ids: set[UUID] = set()
        all_fact_ids: set[UUID] = set()
        for row in rows:
            if row.person_id is not None:
                all_person_ids.add(row.person_id)
            if row.candidate_person_ids:
                all_person_ids.update(row.candidate_person_ids)
            if row.fact_ids:
                all_fact_ids.update(row.fact_ids)

        persons_by_id: dict[UUID, PersonRow] = {}
        if all_person_ids:
            person_rows = (
                await session.scalars(
                    select(PersonRow).where(
                        PersonRow.user_id == scope.user_id,
                        PersonRow.id.in_(list(all_person_ids)),
                    )
                )
            ).all()
            persons_by_id = {p.id: p for p in person_rows}

        facts_by_id: dict[UUID, FactRow] = {}
        if all_fact_ids:
            fact_rows = (
                await session.scalars(
                    select(FactRow).where(
                        FactRow.user_id == scope.user_id,
                        FactRow.id.in_(list(all_fact_ids)),
                    )
                )
            ).all()
            facts_by_id = {f.id: f for f in fact_rows}

        person_name_cache: dict[UUID, str] = {}
        person_role_cache: dict[UUID, str] = {}
        fact_dto_cache: dict[UUID, FactDto] = {}

        def _get_person_name(person_row: PersonRow) -> str:
            cached = person_name_cache.get(person_row.id)
            if cached is None:
                cached = decrypt_person_display_name(self.container.cipher, dek, person_row)
                person_name_cache[person_row.id] = cached
            return cached

        def _get_person_role(person_row: PersonRow) -> str:
            cached = person_role_cache.get(person_row.id)
            if cached is None:
                cached = decrypt_person_role_tag(self.container.cipher, dek, person_row)
                person_role_cache[person_row.id] = cached
            return cached

        def _get_fact_dto(fact_row: FactRow) -> FactDto:
            cached = fact_dto_cache.get(fact_row.id)
            if cached is None:
                cached = fact_row_to_dto(self.container.cipher, dek, fact_row)
                fact_dto_cache[fact_row.id] = cached
            return cached

        valid_tier_values = {t.value for t in Tier}
        hydrated: list[InboxItemDto] = []
        for row in rows:
            payload = decrypt_inbox_payload(self.container.cipher, dek, row)
            summary = strip_forbidden_dev_jargon(str(payload.get("summary") or ""))
            mention_val = payload.get("mention")
            mention = str(mention_val) if isinstance(mention_val, str) and mention_val else None

            person_name: str | None = None
            if row.person_id is not None:
                person_row = persons_by_id.get(row.person_id)
                if person_row is not None and person_row.slug != UNASSIGNED_PERSON_SLUG:
                    person_name = _get_person_name(person_row)

            fact_dtos: list[FactDto] = []
            for fid in row.fact_ids:
                frow = facts_by_id.get(fid)
                if frow is not None:
                    fact_dtos.append(_get_fact_dto(frow))

            candidate_dtos: list[InboxCandidatePersonDto] = []
            for cid in row.candidate_person_ids:
                p = persons_by_id.get(cid)
                if p is not None and p.deleted_at is None and p.slug != UNASSIGNED_PERSON_SLUG:
                    candidate_dtos.append(
                        InboxCandidatePersonDto(
                            person_id=p.id,
                            display_name=_get_person_name(p),
                            monogram=p.monogram,
                            tier=Tier(p.tier),
                            role_tag=_get_person_role(p),
                            state=PersonState(p.state),
                        )
                    )

            raw_stier = payload.get("suggestedTier") or payload.get("suggested_tier")
            suggested_tier: Tier | None = None
            if isinstance(raw_stier, str) and raw_stier in valid_tier_values:
                suggested_tier = Tier(raw_stier)
            elif (
                row.kind == InboxItemKind.NEW_PERSON_CONFIRM.value
                or row.kind == "provisional_person"
            ) and candidate_dtos:
                suggested_tier = candidate_dtos[0].tier

            raw_srole = payload.get("suggestedRoleTag") or payload.get("suggested_role_tag")
            if isinstance(raw_srole, str) and raw_srole.strip():
                suggested_role_tag = strip_forbidden_dev_jargon(raw_srole.strip())
            elif candidate_dtos and candidate_dtos[0].role_tag:
                suggested_role_tag = strip_forbidden_dev_jargon(candidate_dtos[0].role_tag)
            else:
                suggested_role_tag = ""

            hydrated.append(
                InboxItemDto(
                    id=row.id,
                    kind=InboxItemKind(row.kind),
                    status=InboxItemStatus(row.status),
                    person_id=row.person_id if person_name is not None else None,
                    person_name=person_name,
                    capture_id=row.capture_id,
                    record_id=row.record_id,
                    fact_ids=list(row.fact_ids),
                    facts=fact_dtos,
                    candidate_persons=candidate_dtos,
                    summary=summary,
                    mention=mention,
                    suggested_tier=suggested_tier,
                    suggested_role_tag=suggested_role_tag,
                    resolution_action=InboxResolutionAction(row.resolution_action)
                    if row.resolution_action
                    else None,
                    expires_at=row.expires_at,
                    resolved_at=row.resolved_at,
                    created_at=row.created_at,
                )
            )
        return hydrated

    async def _hydrate_inbox_item(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        row: InboxItemRow,
    ) -> InboxItemDto:
        items = await self._hydrate_inbox_items(session, scope=scope, dek=dek, rows=[row])
        return items[0]

    async def list_inbox(
        self,
        *,
        scope: UserScope,
        status: InboxItemStatus = InboxItemStatus.OPEN,
        person_id: UUID | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CursorPage[InboxItemDto]:
        async with self.container.db.user_session(scope) as session:
            dek = await self.container.load_user_dek(session, scope)
            stmt = select(InboxItemRow).where(
                InboxItemRow.user_id == scope.user_id,
                InboxItemRow.status == status.value,
            )
            if person_id is not None:
                stmt = stmt.where(InboxItemRow.person_id == person_id)

            stmt = apply_created_cursor_filter(stmt, InboxItemRow, cursor)
            stmt = stmt.order_by(InboxItemRow.created_at.desc(), InboxItemRow.id.desc()).limit(
                limit + 1
            )
            rows = list((await session.scalars(stmt)).all())

            has_more = len(rows) > limit
            page_rows = rows[:limit]
            next_cursor = (
                build_created_cursor(page_rows[-1].created_at, page_rows[-1].id)
                if has_more and page_rows
                else None
            )
            items = await self._hydrate_inbox_items(session, scope=scope, dek=dek, rows=page_rows)
            return CursorPage(items=items, next_cursor=next_cursor, has_more=has_more)

    async def resolve_inbox_item(
        self,
        *,
        scope: UserScope,
        item_id: UUID,
        req: InboxResolveRequest,
        idem_key: str,
        route_path: str,
    ) -> tuple[InboxResolveResponse | None, IdempotencyHit | None]:
        req_hash = hash_request_payload(
            {"itemId": str(item_id), "body": req.model_dump(mode="json")}
        )
        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="POST",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            item = await session.scalar(
                select(InboxItemRow)
                .where(
                    InboxItemRow.id == item_id,
                    InboxItemRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if item is None:
                raise NotFoundError("Inbox item not found")

            dek = await self.container.load_user_dek(session, scope)
            payload = decrypt_inbox_payload(self.container.cipher, dek, item)
            fallback_mention = (
                str(payload.get("mention")) if payload.get("mention") is not None else None
            )
            valid_tier_values = {t.value for t in Tier}
            raw_payload_tier = payload.get("suggestedTier") or payload.get("suggested_tier")
            payload_tier = (
                Tier(raw_payload_tier)
                if isinstance(raw_payload_tier, str) and raw_payload_tier in valid_tier_values
                else None
            )
            raw_payload_role = payload.get("suggestedRoleTag") or payload.get("suggested_role_tag")
            payload_role_tag = (
                strip_forbidden_dev_jargon(raw_payload_role.strip())[:80]
                if isinstance(raw_payload_role, str) and raw_payload_role.strip()
                else ""
            )
            req_role_tag = (
                strip_forbidden_dev_jargon(req.role_tag.strip())[:80]
                if isinstance(req.role_tag, str) and req.role_tag.strip()
                else ""
            )
            effective_role_tag = req_role_tag or payload_role_tag
            raw_rem_prefs = payload.get("factReminderPrefs")
            fact_reminder_prefs: dict[str, dict[str, Any]] = (
                {
                    str(k): v
                    for k, v in raw_rem_prefs.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
                if isinstance(raw_rem_prefs, dict)
                else {}
            )

            # Check if item.person_id is the internal __unassigned__ placeholder
            current_person_row: PersonRow | None = None
            effective_current_person_id = item.person_id
            current_person_state: PersonState | None = None
            if item.person_id is not None:
                current_person_row = await session.scalar(
                    select(PersonRow).where(
                        PersonRow.id == item.person_id,
                        PersonRow.user_id == scope.user_id,
                    )
                )
                if (
                    current_person_row is not None
                    and current_person_row.slug == UNASSIGNED_PERSON_SLUG
                ):
                    effective_current_person_id = None
                elif current_person_row is not None and current_person_row.deleted_at is None:
                    current_person_state = PersonState(current_person_row.state)

            if item.status != InboxItemStatus.OPEN.value:
                raise ConflictError(
                    f"Inbox item is already {item.status} and cannot be resolved again.",
                    error_code="inbox_not_open",
                )

            # Validate any supplied target_person_id belongs to scope.user_id,
            # has deleted_at IS NULL, and slug != UNASSIGNED_PERSON_SLUG!
            validated_target_person: PersonRow | None = None
            target_person_state: PersonState | None = None
            if req.target_person_id is not None:
                validated_target_person = await require_person_row(
                    session, scope, req.target_person_id
                )
                target_person_state = PersonState(validated_target_person.state)

            try:
                validate_inbox_resolution(
                    InboxResolutionInput(
                        item_kind=InboxItemKind(item.kind),
                        item_status=InboxItemStatus(item.status),
                        action=req.action,
                        current_person_id=effective_current_person_id,
                        target_person_id=req.target_person_id,
                        display_name=req.display_name,
                        fallback_mention=fallback_mention,
                        current_person_state=current_person_state,
                        target_person_state=target_person_state,
                    )
                )
            except InboxDomainError as exc:
                if exc.code in (
                    "inbox_not_open",
                    "active_person_create_conflict",
                    "create_person_conflict",
                    "merge_source_not_provisional",
                ):
                    raise ConflictError(str(exc), error_code=exc.code) from exc
                raise BadRequestError(str(exc), error_code=exc.code) from exc

            now = self.container.clock.now()
            tz_name = await get_user_timezone(session, scope)

            facts = (
                list(
                    (
                        await session.scalars(
                            select(FactRow)
                            .where(
                                FactRow.user_id == scope.user_id,
                                FactRow.id.in_(list(item.fact_ids)),
                            )
                            .with_for_update()
                        )
                    ).all()
                )
                if item.fact_ids
                else []
            )

            linked_record: RecordRow | None = None
            if item.record_id is not None:
                linked_record = await session.scalar(
                    select(RecordRow)
                    .where(
                        RecordRow.id == item.record_id,
                        RecordRow.user_id == scope.user_id,
                    )
                    .with_for_update()
                )

            resolved_fact_ids = [f.id for f in facts]
            superseded_ids: list[UUID] = []
            final_person_id: UUID | None = effective_current_person_id

            # -----------------------------------------------------------------
            # Execute one of the 6 resolution actions
            # -----------------------------------------------------------------
            if req.action is InboxResolutionAction.KEEP_AS_NOTE:
                old_rec_person_id = linked_record.person_id if linked_record is not None else None
                if validated_target_person is not None:
                    final_person_id = validated_target_person.id
                    item.person_id = validated_target_person.id
                if linked_record is not None and linked_record.deleted_at is None:
                    if validated_target_person is not None:
                        linked_record.person_id = validated_target_person.id
                    elif effective_current_person_id is None:
                        placeholder = await _get_or_create_unassigned_placeholder(
                            session,
                            scope=scope,
                            dek=dek,
                            cipher=self.container.cipher,
                            now=now,
                        )
                        linked_record.person_id = placeholder.id
                    linked_record.review_state = RecordReviewState.NOTE_ONLY.value
                    linked_record.updated_at = now
                    linked_record.version += 1
                for fact in facts:
                    if validated_target_person is not None:
                        fact.person_id = validated_target_person.id
                    fact.status = FactStatus.REJECTED.value
                    fact.invalid_at = now
                    fact.updated_at = now
                    fact.version += 1
                await session.flush()
                await cancel_reminders_for_facts(
                    session, user_id=scope.user_id, fact_ids=resolved_fact_ids, now=now
                )
                if (
                    validated_target_person is not None
                    and current_person_row is not None
                    and current_person_row.id != validated_target_person.id
                ):
                    await _cleanup_provisional_person_if_empty(
                        session, scope=scope, person=current_person_row, now=now
                    )
                if validated_target_person is not None:
                    await _cleanup_unassigned_placeholder_if_empty(
                        session, scope=scope, person_id=old_rec_person_id, now=now
                    )

            elif req.action is InboxResolutionAction.DISCARD:
                old_rec_person_id = linked_record.person_id if linked_record is not None else None
                if linked_record is not None and linked_record.deleted_at is None:
                    linked_record.deleted_at = now
                    linked_record.updated_at = now
                    linked_record.version += 1
                    invalidate_decrypted_media_cache(
                        user_id=scope.user_id,
                        material_id=linked_record.id,
                    )
                    if linked_record.media_object_key:
                        invalidate_decrypted_media_cache(
                            user_id=scope.user_id,
                            object_key=linked_record.media_object_key,
                        )
                for fact in facts:
                    fact.status = FactStatus.REJECTED.value
                    fact.invalid_at = now
                    fact.updated_at = now
                    fact.version += 1
                await session.flush()
                await cancel_reminders_for_facts(
                    session, user_id=scope.user_id, fact_ids=resolved_fact_ids, now=now
                )
                # If provisional person now has no active records/facts, archive & soft-delete it
                await _cleanup_provisional_person_if_empty(
                    session, scope=scope, person=current_person_row, now=now
                )
                await _cleanup_unassigned_placeholder_if_empty(
                    session, scope=scope, person_id=old_rec_person_id, now=now
                )

            elif req.action is InboxResolutionAction.CONFIRM:
                target_pid = req.target_person_id or effective_current_person_id
                assert target_pid is not None
                target_person = validated_target_person or await require_person_row(
                    session, scope, target_pid
                )
                was_target_provisional = target_person.state == PersonState.PROVISIONAL.value
                if was_target_provisional:
                    target_person.state = PersonState.ACTIVE.value
                    confirm_tier = req.tier or payload_tier
                    if confirm_tier is not None and target_person.tier != confirm_tier.value:
                        target_person.tier = confirm_tier.value
                        target_person.rank = await next_rank_for_tier(session, scope, confirm_tier)
                    if effective_role_tag and (req_role_tag or target_person.role_tag_enc is None):
                        target_person.role_tag_enc = self.container.cipher.encrypt_str(
                            dek,
                            effective_role_tag,
                            user_id=scope.user_id,
                            table="persons",
                            column="role_tag_enc",
                            row_id=target_person.id,
                        )
                    if req.display_name and req.display_name.strip():
                        await self._apply_provisional_person_rename(
                            session,
                            scope=scope,
                            dek=dek,
                            person=target_person,
                            raw_display_name=req.display_name,
                            item=item,
                            payload=payload,
                            now=now,
                        )
                    target_person.updated_at = now
                    target_person.version += 1
                final_person_id = target_person.id

                prev_rec_person_id = linked_record.person_id if linked_record is not None else None
                if (
                    current_person_row is not None
                    and current_person_row.id != target_person.id
                    and current_person_row.state == PersonState.PROVISIONAL.value
                    and current_person_row.slug != UNASSIGNED_PERSON_SLUG
                    and current_person_row.deleted_at is None
                ):
                    await merge_provisional_person_into_target(
                        session,
                        scope=scope,
                        source_person=current_person_row,
                        target_person=target_person,
                        current_inbox_id=item.id,
                        now=now,
                    )

                ensured_rec = await self._ensure_normal_record_for_target(
                    session,
                    scope=scope,
                    dek=dek,
                    linked_record=linked_record,
                    target_person_id=target_person.id,
                    capture_id=item.capture_id,
                    facts=facts,
                    fallback_summary=str(payload.get("summary") or ""),
                    now=now,
                )
                item.record_id = ensured_rec.id
                item.person_id = target_person.id
                superseded_ids = await self._confirm_facts_and_reminders(
                    session,
                    scope=scope,
                    dek=dek,
                    facts=facts,
                    target_person_id=target_person.id,
                    record_id=ensured_rec.id,
                    override_trigger_date=req.trigger_date,
                    tz_name=tz_name,
                    now=now,
                    fact_reminder_prefs=fact_reminder_prefs,
                )
                if (
                    current_person_row is not None
                    and current_person_row.id != target_person.id
                    and current_person_row.deleted_at is None
                ):
                    await _cleanup_provisional_person_if_empty(
                        session, scope=scope, person=current_person_row, now=now
                    )
                await _cleanup_unassigned_placeholder_if_empty(
                    session, scope=scope, person_id=prev_rec_person_id, now=now
                )

            elif req.action is InboxResolutionAction.ASSIGN_PERSON:
                assert validated_target_person is not None
                target_person = validated_target_person
                if target_person.state == PersonState.PROVISIONAL.value:
                    target_person.state = PersonState.ACTIVE.value
                    target_person.updated_at = now
                    target_person.version += 1
                final_person_id = target_person.id

                prev_rec_person_id = linked_record.person_id if linked_record is not None else None
                if (
                    current_person_row is not None
                    and current_person_row.id != target_person.id
                    and current_person_row.state == PersonState.PROVISIONAL.value
                    and current_person_row.slug != UNASSIGNED_PERSON_SLUG
                    and current_person_row.deleted_at is None
                ):
                    await merge_provisional_person_into_target(
                        session,
                        scope=scope,
                        source_person=current_person_row,
                        target_person=target_person,
                        current_inbox_id=item.id,
                        now=now,
                    )

                ensured_rec = await self._ensure_normal_record_for_target(
                    session,
                    scope=scope,
                    dek=dek,
                    linked_record=linked_record,
                    target_person_id=target_person.id,
                    capture_id=item.capture_id,
                    facts=facts,
                    fallback_summary=str(payload.get("summary") or ""),
                    now=now,
                )
                item.person_id = target_person.id
                item.record_id = ensured_rec.id

                superseded_ids = await self._confirm_facts_and_reminders(
                    session,
                    scope=scope,
                    dek=dek,
                    facts=facts,
                    target_person_id=target_person.id,
                    record_id=ensured_rec.id,
                    override_trigger_date=req.trigger_date,
                    tz_name=tz_name,
                    now=now,
                    fact_reminder_prefs=fact_reminder_prefs,
                )
                if (
                    current_person_row is not None
                    and current_person_row.id != target_person.id
                    and current_person_row.deleted_at is None
                ):
                    await _cleanup_provisional_person_if_empty(
                        session, scope=scope, person=current_person_row, now=now
                    )
                await _cleanup_unassigned_placeholder_if_empty(
                    session, scope=scope, person_id=prev_rec_person_id, now=now
                )

            elif req.action is InboxResolutionAction.CREATE_PERSON:
                provisional_person: PersonRow | None = None
                if (
                    current_person_row is not None
                    and current_person_row.slug != UNASSIGNED_PERSON_SLUG
                    and current_person_row.deleted_at is None
                ):
                    if current_person_row.state != PersonState.PROVISIONAL.value:
                        raise ConflictError(
                            "Cannot execute create_person on an already active or archived person; "
                            "use 'confirm' to confirm facts without altering their tier.",
                            error_code="active_person_create_conflict",
                        )
                    provisional_person = current_person_row
                elif validated_target_person is not None:
                    if validated_target_person.state != PersonState.PROVISIONAL.value:
                        raise ConflictError(
                            "Cannot execute create_person targeting an already active or existing "
                            "person; use 'confirm' or 'assign_person' instead.",
                            error_code="active_person_create_conflict",
                        )
                    provisional_person = validated_target_person

                desired_tier = (
                    req.tier
                    or payload_tier
                    or (
                        Tier(provisional_person.tier)
                        if provisional_person is not None
                        else Tier.CRYSTAL
                    )
                )

                if provisional_person is not None:
                    # Promote existing PROVISIONAL person to ACTIVE (never mutates ACTIVE persons)
                    provisional_person.state = PersonState.ACTIVE.value
                    if provisional_person.tier != desired_tier.value:
                        provisional_person.tier = desired_tier.value
                        provisional_person.rank = await next_rank_for_tier(
                            session, scope, desired_tier
                        )
                    if effective_role_tag and (
                        req_role_tag or provisional_person.role_tag_enc is None
                    ):
                        provisional_person.role_tag_enc = self.container.cipher.encrypt_str(
                            dek,
                            effective_role_tag,
                            user_id=scope.user_id,
                            table="persons",
                            column="role_tag_enc",
                            row_id=provisional_person.id,
                        )
                    if req.display_name and req.display_name.strip():
                        await self._apply_provisional_person_rename(
                            session,
                            scope=scope,
                            dek=dek,
                            person=provisional_person,
                            raw_display_name=req.display_name,
                            item=item,
                            payload=payload,
                            now=now,
                        )
                    provisional_person.updated_at = now
                    provisional_person.version += 1
                    promoted_person = provisional_person
                else:
                    name_to_create = (req.display_name or fallback_mention or "").strip()
                    if is_descriptive_non_name_phrase(name_to_create):
                        raise ValidationFailedError(
                            "请输入真实人物称呼，不可使用非人名描述短语建页。",
                            error_code="invalid_person_name",
                        )
                    promoted_person = await create_person_with_primary_alias(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        display_name=name_to_create,
                        tier=desired_tier,
                        state=PersonState.ACTIVE,
                        now=now,
                    )
                    if effective_role_tag:
                        promoted_person.role_tag_enc = self.container.cipher.encrypt_str(
                            dek,
                            effective_role_tag,
                            user_id=scope.user_id,
                            table="persons",
                            column="role_tag_enc",
                            row_id=promoted_person.id,
                        )
                        await session.flush()

                final_person_id = promoted_person.id
                prev_rec_person_id = linked_record.person_id if linked_record is not None else None
                ensured_rec = await self._ensure_normal_record_for_target(
                    session,
                    scope=scope,
                    dek=dek,
                    linked_record=linked_record,
                    target_person_id=promoted_person.id,
                    capture_id=item.capture_id,
                    facts=facts,
                    fallback_summary=str(payload.get("summary") or ""),
                    now=now,
                )
                item.person_id = promoted_person.id
                item.record_id = ensured_rec.id

                superseded_ids = await self._confirm_facts_and_reminders(
                    session,
                    scope=scope,
                    dek=dek,
                    facts=facts,
                    target_person_id=promoted_person.id,
                    record_id=ensured_rec.id,
                    override_trigger_date=req.trigger_date,
                    tz_name=tz_name,
                    now=now,
                    fact_reminder_prefs=fact_reminder_prefs,
                )
                await _cleanup_unassigned_placeholder_if_empty(
                    session, scope=scope, person_id=prev_rec_person_id, now=now
                )

            elif req.action is InboxResolutionAction.MERGE_PERSON:
                assert validated_target_person is not None
                if current_person_row is None or current_person_row.deleted_at is not None:
                    raise NotFoundError("Provisional source person not found for merge")
                if current_person_row.state != PersonState.PROVISIONAL.value:
                    raise ConflictError(
                        "merge_person can only merge a provisional source person.",
                        error_code="merge_source_not_provisional",
                    )
                target_person = validated_target_person
                if target_person.state == PersonState.PROVISIONAL.value:
                    target_person.state = PersonState.ACTIVE.value
                    target_person.updated_at = now
                    target_person.version += 1

                await merge_provisional_person_into_target(
                    session,
                    scope=scope,
                    source_person=current_person_row,
                    target_person=target_person,
                    current_inbox_id=item.id,
                    now=now,
                )
                final_person_id = target_person.id
                item.person_id = target_person.id

                ensured_rec = await self._ensure_normal_record_for_target(
                    session,
                    scope=scope,
                    dek=dek,
                    linked_record=linked_record,
                    target_person_id=target_person.id,
                    capture_id=item.capture_id,
                    facts=facts,
                    fallback_summary=str(payload.get("summary") or ""),
                    now=now,
                )
                item.record_id = ensured_rec.id
                superseded_ids = await self._confirm_facts_and_reminders(
                    session,
                    scope=scope,
                    dek=dek,
                    facts=facts,
                    target_person_id=target_person.id,
                    record_id=ensured_rec.id,
                    override_trigger_date=req.trigger_date,
                    tz_name=tz_name,
                    now=now,
                    fact_reminder_prefs=fact_reminder_prefs,
                )

            item.status = InboxItemStatus.RESOLVED.value
            item.resolution_action = req.action.value
            item.resolved_at = now
            await session.flush()

            await sync_capture_status_after_inbox_resolution(
                session,
                scope=scope,
                capture_id=item.capture_id,
                now=now,
            )

            hydrated = await self._hydrate_inbox_item(session, scope=scope, dek=dek, row=item)
            resp = InboxResolveResponse(
                item=hydrated,
                resolved_fact_ids=resolved_fact_ids,
                superseded_fact_ids=superseded_ids,
                target_person_id=final_person_id,
            )
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=resp.model_dump(mode="json", by_alias=True),
            )
            return resp, None

    async def _apply_provisional_person_rename(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        person: PersonRow,
        raw_display_name: str,
        item: InboxItemRow,
        payload: dict[str, Any],
        now: datetime,
    ) -> None:
        clean_name = strip_forbidden_dev_jargon(raw_display_name.strip())
        if not clean_name or is_descriptive_non_name_phrase(clean_name):
            raise ValidationFailedError(
                "请输入真实人物称呼，不可使用非人名描述短语。",
                error_code="invalid_person_name",
            )
        person.display_name_enc = self.container.cipher.encrypt_str(
            dek,
            clean_name,
            user_id=scope.user_id,
            table="persons",
            column="display_name_enc",
            row_id=person.id,
        )
        person.monogram = derive_monogram(clean_name)
        norm = normalize_alias_for_index(clean_name)
        if norm:
            from mindweave.core.crypto import ALIAS_BLIND_INDEX_DOMAIN

            hmac_val = self.container.cipher.compute_user_blind_index(
                user_id=scope.user_id,
                dek=dek,
                domain=ALIAS_BLIND_INDEX_DOMAIN,
                normalized_value=norm,
            )
            person_aliases = (
                await session.scalars(
                    select(PersonAliasRow).where(
                        PersonAliasRow.user_id == scope.user_id,
                        PersonAliasRow.person_id == person.id,
                    )
                )
            ).all()
            matched_alias: PersonAliasRow | None = None
            for arow in person_aliases:
                if arow.alias_hmac == hmac_val:
                    matched_alias = arow
                elif arow.is_primary:
                    arow.is_primary = False
            if matched_alias is None:
                existing_alias = await session.scalar(
                    select(PersonAliasRow).where(
                        PersonAliasRow.user_id == scope.user_id,
                        PersonAliasRow.person_id == person.id,
                        PersonAliasRow.alias_hmac == hmac_val,
                    )
                )
                matched_alias = existing_alias
            if matched_alias is None:
                aid = new_id()
                session.add(
                    PersonAliasRow(
                        id=aid,
                        user_id=scope.user_id,
                        person_id=person.id,
                        alias_hmac=hmac_val,
                        alias_enc=self.container.cipher.encrypt_str(
                            dek,
                            clean_name,
                            user_id=scope.user_id,
                            table="person_aliases",
                            column="alias_enc",
                            row_id=aid,
                        ),
                        kind="name",
                        is_primary=True,
                        created_at=now,
                    )
                )
            else:
                matched_alias.is_primary = True
        updated_payload = {**payload, "mention": clean_name}
        item.payload_enc = self.container.cipher.encrypt_json(
            dek,
            updated_payload,
            user_id=scope.user_id,
            table="inbox_items",
            column="payload_enc",
            row_id=item.id,
        )

    async def _ensure_normal_record_for_target(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        linked_record: RecordRow | None,
        target_person_id: UUID,
        capture_id: UUID | None,
        facts: list[FactRow],
        fallback_summary: str,
        now: Any,
    ) -> RecordRow:
        if linked_record is not None and linked_record.deleted_at is None:
            linked_record.person_id = target_person_id
            linked_record.review_state = RecordReviewState.NORMAL.value
            linked_record.updated_at = now
            linked_record.version += 1
            await session.flush()
            return linked_record

        contents = [
            decrypt_fact_content(self.container.cipher, dek, f).strip().rstrip("。；; ")
            for f in facts
        ]
        non_empty_contents = [c for c in contents if c]
        joined_contents = ("。".join(non_empty_contents) + "。") if non_empty_contents else ""
        body_text = fallback_summary.strip() or joined_contents or "已确认记录"
        body_text = strip_forbidden_dev_jargon(body_text).replace("。；", "。") or "已确认记录"
        title_text = build_natural_slip_tag("", body_text)
        rec_id = new_id()
        tz_name = await get_user_timezone(session, scope)
        rec = RecordRow(
            id=rec_id,
            user_id=scope.user_id,
            person_id=target_person_id,
            capture_id=capture_id,
            kind=RecordKind.NOTE.value,
            title_enc=self.container.cipher.encrypt_str(
                dek,
                title_text,
                user_id=scope.user_id,
                table="records",
                column="title_enc",
                row_id=rec_id,
            ),
            body_enc=self.container.cipher.encrypt_str(
                dek,
                body_text,
                user_id=scope.user_id,
                table="records",
                column="body_enc",
                row_id=rec_id,
            ),
            snippet_enc=self.container.cipher.encrypt_str(
                dek,
                body_text[:60],
                user_id=scope.user_id,
                table="records",
                column="snippet_enc",
                row_id=rec_id,
            ),
            happened_on=_local_today(now, tz_name),
            pinned=True,
            review_state=RecordReviewState.NORMAL.value,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(rec)
        await session.flush()
        return rec

    async def _confirm_facts_and_reminders(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        facts: list[FactRow],
        target_person_id: UUID,
        record_id: UUID,
        override_trigger_date: Any,
        tz_name: str,
        now: Any,
        fact_reminder_prefs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[UUID]:
        all_superseded: list[UUID] = []
        for fact in facts:
            fact.person_id = target_person_id
            fact.record_id = record_id
            if override_trigger_date is not None and fact.type in (
                FactType.DATE.value,
                FactType.PROMISE.value,
                FactType.EVENT.value,
                FactType.WISH.value,
            ):
                fact.trigger_date = override_trigger_date
            fact.status = FactStatus.CONFIRMED.value
            fact.pending_reason = None
            fact.invalid_at = None
            fact.valid_at = now
            fact.updated_at = now
            fact.version += 1
            await session.flush()

            content = decrypt_fact_content(self.container.cipher, dek, fact)
            sup_ids = await apply_bitemporal_supersession_for_fact(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
                new_fact=fact,
                new_fact_content=content,
                now=now,
            )
            all_superseded.extend(sup_ids)

            if fact.type in (
                FactType.DATE.value,
                FactType.PROMISE.value,
                FactType.EVENT.value,
                FactType.WISH.value,
            ):
                rem_pref = (fact_reminder_prefs or {}).get(str(fact.id))
                if rem_pref is not None and override_trigger_date is None:
                    pref_should = bool(rem_pref.get("shouldRemind", False))
                    raw_rec = rem_pref.get("recurrence")
                    if not pref_should or raw_rec == "none":
                        await cancel_reminders_for_facts(
                            session, user_id=scope.user_id, fact_ids=[fact.id], now=now
                        )
                        continue
                    explicit_rec: ReminderRecurrenceLiteral = (
                        "yearly" if raw_rec == "yearly" else "once"
                    )
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        fact=fact,
                        fact_content=content,
                        desired_status=ReminderStatus.ACTIVE,
                        now=now,
                        tz_name=tz_name,
                        explicit_recurrence=explicit_rec,
                    )
                elif rem_pref is not None and override_trigger_date is not None:
                    raw_rec = rem_pref.get("recurrence")
                    override_rec: ReminderRecurrenceLiteral = (
                        "yearly" if raw_rec == "yearly" else "once"
                    )
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        fact=fact,
                        fact_content=content,
                        desired_status=ReminderStatus.ACTIVE,
                        now=now,
                        tz_name=tz_name,
                        explicit_recurrence=override_rec,
                    )
                else:
                    await upsert_reminder_for_fact(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        fact=fact,
                        fact_content=content,
                        desired_status=ReminderStatus.ACTIVE,
                        now=now,
                        tz_name=tz_name,
                    )
        return all_superseded

    # =========================================================================
    # Encrypted PeerRepresentationCard, Profile Slots & Ephemeral Retrieval
    # =========================================================================

    async def save_person_peer_card(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        card: PeerRepresentationCard,
        allowed_person_record_ids: AbstractSet[str] | None = None,
    ) -> PeerRepresentationCard:
        """Validate `>= 2` first-hand citations and persist DEK-encrypted `PeerRepresentationCard`."""
        async with self.container.db.user_session(scope) as session:
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            return await save_encrypted_peer_card(
                session,
                scope=scope,
                person_id=person_id,
                dek=dek,
                cipher=self.container.cipher,
                card=card,
                allowed_person_record_ids=allowed_person_record_ids,
                now=now,
            )

    async def get_person_peer_card(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
    ) -> PeerRepresentationCard | None:
        """Load and DEK-decrypt `PeerRepresentationCard` for `person_id`."""
        async with self.container.db.user_session(scope) as session:
            dek = await self.container.load_user_dek(session, scope)
            return await load_encrypted_peer_card(
                session,
                scope=scope,
                person_id=person_id,
                dek=dek,
                cipher=self.container.cipher,
            )

    async def list_person_profile_slots(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        include_superseded: bool = True,
    ) -> list[ProfileSlotEntry]:
        """Load confirmed facts projected as `(topic, sub_topic)` `ProfileSlotEntry` items."""
        async with self.container.db.user_session(scope) as session:
            await require_person_row(session, scope, person_id)
            dek = await self.container.load_user_dek(session, scope)
            return await load_person_profile_slot_entries(
                session,
                scope=scope,
                person_id=person_id,
                dek=dek,
                cipher=self.container.cipher,
                include_superseded=include_superseded,
            )

    async def consolidate_person_fact_slots(
        self,
        *,
        scope: UserScope,
        fact_id: UUID,
        llm_superseded_indices: Sequence[int] = (),
    ) -> list[BiTemporalConsolidationPatch]:
        """Run 4-timestamp semantic slot consolidation & `0..K-1` integer supersession on `fact_id`."""
        async with self.container.db.user_session(scope) as session:
            fact = await session.scalar(
                select(FactRow)
                .where(FactRow.id == fact_id, FactRow.user_id == scope.user_id)
                .with_for_update()
            )
            if fact is None:
                raise NotFoundError("Fact not found")
            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            content = decrypt_fact_content(self.container.cipher, dek, fact)
            return await apply_semantic_consolidation_for_fact(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
                new_fact=fact,
                new_fact_content=content,
                now=now,
                llm_superseded_indices=llm_superseded_indices,
            )

    @staticmethod
    def rank_circle_memories(
        query: str,
        decrypted_docs: Sequence[DecryptedMemorySlice],
        *,
        person_aliases: Mapping[str, Any] | None = None,
        token_budget: int = 3500,
        top_k: int | None = None,
    ) -> list[RankedMemorySlice]:
        """Rank per-request decrypted cross-circle memories in RAM (`0` plaintext DB vectors)."""
        retriever = EphemeralHybridRetriever()
        return retriever.rank_across_circle(
            query,
            decrypted_docs,
            person_aliases=person_aliases,
            token_budget=token_budget,
            top_k=top_k,
        )
