"""Reassignment alias self-learning & `atomic-crm` `O(1)` zero-re-encryption contact merge.

Clean-room synthesis adapted from:
- User reassignment feedback loop: when a user reassigns `"老陈"` -> `"陈屿"`, boosts the
  DEK-encrypted alias affinity stored under `PersonRow.visual_tokens["_alias_affinities_enc"]`
  and ensures a blind-indexed `PersonAliasRow` exists on the target contact.
- `marmelab/atomic-crm` (`MIT`) + `ADR-009` AAD invariant: because per-field AES-256-GCM AAD is
  `f"{user_id}:{table}:{column}:{row_id}"` (independent of `person_id`!), merging a duplicate
  provisional contact updates `person_id` foreign-key pointers in `O(1)` bulk SQL statements
  with `0` child ciphertext re-encryptions.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.crypto import EnvelopeCipher, normalize_alias_for_index
from mindweave.core.errors import ConflictError, NotFoundError
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    FactRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    ReminderRow,
)
from mindweave.modules.capture.domain.routing import is_non_person_stopword_mention
from mindweave.modules.people.infra.repository import ALIAS_BLIND_INDEX_DOMAIN
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    AliasKind,
    PersonState,
    RecordReviewState,
)
from mindweave.shared.scopes import UserScope

ALIAS_AFFINITIES_FIELD_NAME = "_alias_affinities_enc"


def compute_updated_alias_affinities(
    current_affinities: Mapping[str, float],
    alias_mention: str,
    *,
    boost_delta: float = 0.35,
    max_affinity: float = 3.0,
) -> dict[str, float]:
    """Deterministically boost alias affinity weight on user reassignment (ignoring pronouns)."""
    cleaned = alias_mention.strip()
    if not cleaned or is_non_person_stopword_mention(cleaned):
        return dict(current_affinities)

    updated = {str(k): float(v) for k, v in current_affinities.items()}
    prior = updated.get(cleaned, 1.0)
    updated[cleaned] = round(min(max_affinity, max(1.0, prior) + boost_delta), 4)
    return updated


def encrypt_alias_affinities(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    user_id: UUID,
    person_id: UUID,
    affinities: Mapping[str, float],
) -> bytes:
    """Encrypt learned alias affinity map with user DEK and person-bound AAD."""
    payload = {str(k): float(v) for k, v in affinities.items()}
    return cipher.encrypt_json(
        dek,
        payload,
        user_id=user_id,
        table="persons",
        column=ALIAS_AFFINITIES_FIELD_NAME,
        row_id=person_id,
    )


def decrypt_alias_affinities(
    cipher: EnvelopeCipher,
    dek: bytes,
    ciphertext: bytes,
    *,
    user_id: UUID,
    person_id: UUID,
) -> dict[str, float]:
    """Decrypt learned alias affinity map bound to `(user_id, person_id)` AAD."""
    raw = cipher.decrypt_json(
        dek,
        ciphertext,
        user_id=user_id,
        table="persons",
        column=ALIAS_AFFINITIES_FIELD_NAME,
        row_id=person_id,
    )
    if not isinstance(raw, dict):
        return {}
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, int | float)}


async def load_person_alias_affinities(
    session: AsyncSession,
    *,
    scope: UserScope,
    dek: bytes,
    cipher: EnvelopeCipher,
    person_id: UUID,
) -> dict[str, float]:
    """Load DEK-decrypted alias affinities for `person_id`, returning `{}` when unset."""
    person = await session.scalar(
        select(PersonRow).where(
            PersonRow.id == person_id,
            PersonRow.user_id == scope.user_id,
            PersonRow.deleted_at.is_(None),
            PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
        )
    )
    if person is None:
        raise NotFoundError("Person not found")
    b64_ct = (person.visual_tokens or {}).get(ALIAS_AFFINITIES_FIELD_NAME)
    if not isinstance(b64_ct, str) or not b64_ct:
        return {}
    ct = base64.b64decode(b64_ct.encode("ascii"))
    return decrypt_alias_affinities(
        cipher,
        dek,
        ct,
        user_id=scope.user_id,
        person_id=person_id,
    )


async def record_alias_reassignment(
    session: AsyncSession,
    *,
    scope: UserScope,
    dek: bytes,
    cipher: EnvelopeCipher,
    alias_mention: str,
    target_person_id: UUID,
    register_alias_row: bool = True,
    now: datetime | None = None,
) -> dict[str, float]:
    """Boost DEK-encrypted alias affinity on `target_person_id` and register nickname alias."""
    effective_now = now or datetime.now(UTC)
    person = await session.scalar(
        select(PersonRow)
        .where(
            PersonRow.id == target_person_id,
            PersonRow.user_id == scope.user_id,
            PersonRow.deleted_at.is_(None),
            PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
        )
        .with_for_update()
    )
    if person is None:
        raise NotFoundError("Target person not found")

    cleaned = alias_mention.strip()
    existing_b64 = (person.visual_tokens or {}).get(ALIAS_AFFINITIES_FIELD_NAME)
    current: dict[str, float] = {}
    if isinstance(existing_b64, str) and existing_b64:
        current = decrypt_alias_affinities(
            cipher,
            dek,
            base64.b64decode(existing_b64.encode("ascii")),
            user_id=scope.user_id,
            person_id=target_person_id,
        )

    updated = compute_updated_alias_affinities(current, cleaned)
    if updated == current:
        return current

    ct = encrypt_alias_affinities(
        cipher,
        dek,
        user_id=scope.user_id,
        person_id=target_person_id,
        affinities=updated,
    )
    merged_tokens = dict(person.visual_tokens or {})
    merged_tokens[ALIAS_AFFINITIES_FIELD_NAME] = base64.b64encode(ct).decode("ascii")
    person.visual_tokens = merged_tokens
    person.updated_at = effective_now

    norm = normalize_alias_for_index(cleaned)
    if register_alias_row and norm:
        alias_hmac = cipher.compute_user_blind_index(
            user_id=scope.user_id,
            dek=dek,
            domain=ALIAS_BLIND_INDEX_DOMAIN,
            normalized_value=norm,
        )
        already = await session.scalar(
            select(PersonAliasRow.id).where(
                PersonAliasRow.user_id == scope.user_id,
                PersonAliasRow.person_id == target_person_id,
                PersonAliasRow.alias_hmac == alias_hmac,
            )
        )
        if already is None:
            alias_id = new_id()
            session.add(
                PersonAliasRow(
                    id=alias_id,
                    user_id=scope.user_id,
                    person_id=target_person_id,
                    alias_hmac=alias_hmac,
                    alias_enc=cipher.encrypt_str(
                        dek,
                        cleaned,
                        user_id=scope.user_id,
                        table="person_aliases",
                        column="alias_enc",
                        row_id=alias_id,
                    ),
                    kind=AliasKind.NICKNAME.value,
                    is_primary=False,
                    created_at=effective_now,
                )
            )

    await session.flush()
    return updated


@dataclass(frozen=True, slots=True)
class ZeroReencryptMergePlan:
    """`atomic-crm`-inspired `O(1)` contact merge plan exploiting `ADR-009` `person_id`-free AAD."""

    user_id: UUID
    source_person_id: UUID
    target_person_id: UUID
    record_ids: tuple[UUID, ...] = ()
    fact_ids: tuple[UUID, ...] = ()
    reminder_ids: tuple[UUID, ...] = ()
    inbox_item_ids: tuple[UUID, ...] = ()
    pointer_update_tables: tuple[str, ...] = (
        "person_aliases",
        "records",
        "facts",
        "reminders",
        "inbox_items",
    )
    ciphertexts_reencrypted: int = 0
    executed_at: datetime | None = None

    def verify_child_ciphertext_unchanged(
        self,
        cipher: EnvelopeCipher,
        dek: bytes,
        ciphertext: bytes,
        *,
        table: str,
        column: str,
        row_id: UUID,
    ) -> str:
        """Verify a child row's AES-256-GCM ciphertext decrypts identically after pointer merge."""
        return cipher.decrypt_str(
            dek,
            ciphertext,
            user_id=self.user_id,
            table=table,
            column=column,
            row_id=row_id,
        )


def plan_zero_reencrypt_person_merge(
    *,
    user_id: UUID,
    source_person_id: UUID,
    target_person_id: UUID,
    record_ids: Sequence[UUID] = (),
    fact_ids: Sequence[UUID] = (),
    reminder_ids: Sequence[UUID] = (),
    inbox_item_ids: Sequence[UUID] = (),
) -> ZeroReencryptMergePlan:
    """Build a deterministic `O(1)` pointer-reassignment plan with `0` child re-encryptions."""
    if source_person_id == target_person_id:
        raise ValueError("source_person_id and target_person_id must be distinct.")
    return ZeroReencryptMergePlan(
        user_id=user_id,
        source_person_id=source_person_id,
        target_person_id=target_person_id,
        record_ids=tuple(record_ids),
        fact_ids=tuple(fact_ids),
        reminder_ids=tuple(reminder_ids),
        inbox_item_ids=tuple(inbox_item_ids),
        ciphertexts_reencrypted=0,
        executed_at=None,
    )


async def execute_zero_reencrypt_person_merge(
    session: AsyncSession,
    *,
    scope: UserScope,
    source_person_id: UUID,
    target_person_id: UUID,
    now: datetime | None = None,
) -> ZeroReencryptMergePlan:
    """Execute `O(1)` bulk SQL pointer merge without decrypting or re-encrypting child rows."""
    if source_person_id == target_person_id:
        raise ConflictError("Cannot merge a person into itself.")

    effective_now = now or datetime.now(UTC)
    source = await session.scalar(
        select(PersonRow)
        .where(
            PersonRow.id == source_person_id,
            PersonRow.user_id == scope.user_id,
            PersonRow.deleted_at.is_(None),
        )
        .with_for_update()
    )
    target = await session.scalar(
        select(PersonRow)
        .where(
            PersonRow.id == target_person_id,
            PersonRow.user_id == scope.user_id,
            PersonRow.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if source is None or target is None:
        raise NotFoundError("Source or target person not found for merge.")

    target_hmacs = list(
        (
            await session.scalars(
                select(PersonAliasRow.alias_hmac).where(
                    PersonAliasRow.user_id == scope.user_id,
                    PersonAliasRow.person_id == target_person_id,
                )
            )
        ).all()
    )
    if target_hmacs:
        await session.execute(
            delete(PersonAliasRow).where(
                PersonAliasRow.user_id == scope.user_id,
                PersonAliasRow.person_id == source_person_id,
                PersonAliasRow.alias_hmac.in_(target_hmacs),
            )
        )

    await session.execute(
        update(PersonAliasRow)
        .where(
            PersonAliasRow.user_id == scope.user_id,
            PersonAliasRow.person_id == source_person_id,
        )
        .values(
            person_id=target_person_id,
            is_primary=False,
            kind=AliasKind.NICKNAME.value,
        )
    )
    await session.execute(
        update(RecordRow)
        .where(
            RecordRow.user_id == scope.user_id,
            RecordRow.person_id == source_person_id,
        )
        .values(
            person_id=target_person_id,
            review_state=RecordReviewState.NORMAL.value,
            updated_at=effective_now,
        )
    )
    await session.execute(
        update(FactRow)
        .where(
            FactRow.user_id == scope.user_id,
            FactRow.person_id == source_person_id,
        )
        .values(person_id=target_person_id, updated_at=effective_now)
    )
    await session.execute(
        update(ReminderRow)
        .where(
            ReminderRow.user_id == scope.user_id,
            ReminderRow.person_id == source_person_id,
        )
        .values(person_id=target_person_id, updated_at=effective_now)
    )
    await session.execute(
        update(InboxItemRow)
        .where(
            InboxItemRow.user_id == scope.user_id,
            InboxItemRow.person_id == source_person_id,
        )
        .values(person_id=target_person_id)
    )

    source.state = PersonState.ARCHIVED.value
    source.archived_at = effective_now
    source.deleted_at = effective_now
    source.updated_at = effective_now
    source.version += 1
    await session.flush()

    return ZeroReencryptMergePlan(
        user_id=scope.user_id,
        source_person_id=source_person_id,
        target_person_id=target_person_id,
        ciphertexts_reencrypted=0,
        executed_at=effective_now,
    )
