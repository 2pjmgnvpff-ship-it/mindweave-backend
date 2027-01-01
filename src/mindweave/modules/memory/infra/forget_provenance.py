"""True Cryptographic Forget provenance scrubber & deterministic Living-Page DB rebuilders.

Implements atomic 5-target provenance scrubbing across:
1. `RecordRow` (`deleted_at = now`) & `FactRow` (`status = 'rejected'`, `invalid_at = now`) + reminders
2. `ChatCitationRow` deletion & `ChatMessageRow.excluded_from_context = True` (or physical deletion)
3. `ChatThreadRow.rolling_summary_enc = None` reset (never patching summaries with "forget X" prompts)
4. Synchronous `PersonRow.person_page_enc` & `PeerRepresentationCard` deterministic rebuild
5. Synchronous `SocialCircleRow.circle_page_enc` rebuild & `ProactiveSparkRow` purge
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.orm import (
    CaptureRow,
    ChatCitationRow,
    ChatMessageRow,
    ChatThreadRow,
    ExportJobRow,
    FactRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    ReminderRow,
    SocialCircleRow,
)
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemorySlice,
    EphemeralHybridRetriever,
    build_person_alias_automaton,
    tokenize_for_ephemeral_search,
    tokenize_words_for_provenance_scrub,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _ASCII_TOKEN_RE as _ASCII_TOKEN_RE,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _ENGLISH_STOP_WORDS as _ENGLISH_STOP_WORDS,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _EXPLICIT_DATE_SPAN_RE as _EXPLICIT_DATE_SPAN_RE,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _GENERIC_SCRUB_STOP_TERMS as _GENERIC_SCRUB_STOP_TERMS,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _PURE_NUMERIC_OR_DATE_RE as _PURE_NUMERIC_OR_DATE_RE,
)
from mindweave.modules.memory.domain.forget_matcher import (
    ForgetScrubMatcher as ForgetScrubMatcher,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _all_date_spans_match as _all_date_spans_match,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _date_span_matches_searchable_text as _date_span_matches_searchable_text,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _explicit_phrase_matches_in_text as _explicit_phrase_matches_in_text,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _ExplicitDateSpan as _ExplicitDateSpan,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _extract_explicit_date_spans as _extract_explicit_date_spans,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _extract_json_string_values as _extract_json_string_values,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _format_date_searchable_aliases as _format_date_searchable_aliases,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _is_high_specificity_exclusive_term as _is_high_specificity_exclusive_term,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _is_nontrivial_scrub_phrase as _is_nontrivial_scrub_phrase,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _raw_explicit_phrase_matches_in_text as _raw_explicit_phrase_matches_in_text,
)
from mindweave.modules.memory.domain.forget_matcher import (
    _term_matches_in_text as _term_matches_in_text,
)
from mindweave.modules.memory.domain.living_pages import (
    CirclePage,
    PersonPage,
    _prune_claims_to_allowed_records,
    is_practical_note_fact_type,
    synthesize_deterministic_circle_page,
    synthesize_deterministic_person_page,
)
from mindweave.modules.memory.domain.peer_representation import (
    PeerCardValidationError,
    PeerRepresentationCard,
    RawEpisodeBullet,
    _canonical_rec_tag,
)
from mindweave.modules.memory.infra.reminders_helper import cancel_reminders_for_facts
from mindweave.modules.memory.infra.repository import (
    decrypt_fact_content,
    decrypt_person_display_name,
    decrypt_person_role_tag,
    decrypt_record_fields,
    load_encrypted_peer_card,
    save_encrypted_peer_card,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    ChatRole,
    ExportStatus,
    FactStatus,
    FactType,
    PersonState,
    RecordReviewState,
    ReminderStatus,
    Tier,
)
from mindweave.shared.scopes import UserScope

_PEER_CARD_VISUAL_FIELD = "_peer_card_enc"
_TOPIC_BM25_PRECISION_THRESHOLD = 3.5


@dataclass(frozen=True, slots=True)
class ForgetProvenanceStats:
    """Structured receipt produced by `scrub_forgotten_provenance_in_session`."""

    dry_run: bool
    scrubbed_record_count: int
    scrubbed_fact_count: int
    excluded_chat_message_count: int
    deleted_chat_message_count: int
    reset_thread_summary_count: int
    rebuilt_person_page_count: int
    rebuilt_circle_page_count: int
    purged_spark_count: int
    matched_record_ids: tuple[UUID, ...] = ()
    matched_fact_ids: tuple[UUID, ...] = ()
    matched_snippets: tuple[str, ...] = ()
    deleted_blob_keys: tuple[str, ...] = ()
    scrubbed_capture_count: int = 0
    scrubbed_inbox_count: int = 0
    scrubbed_reminder_count: int = 0
    affected_person_ids: tuple[UUID, ...] = ()

    @property
    def total_affected_count(self) -> int:
        return (
            self.scrubbed_record_count
            + self.scrubbed_fact_count
            + self.excluded_chat_message_count
            + self.deleted_chat_message_count
            + self.reset_thread_summary_count
            + self.rebuilt_person_page_count
            + self.rebuilt_circle_page_count
            + self.purged_spark_count
            + self.scrubbed_capture_count
            + self.scrubbed_inbox_count
            + self.scrubbed_reminder_count
        )


_PERSON_PAGE_FACT_REV_KEY = "_fact_rev_sig"


def decrypt_person_page_with_fact_rev(
    cipher: EnvelopeCipher,
    dek: bytes,
    person_row: PersonRow,
) -> tuple[PersonPage | None, int | None]:
    """Decrypt `persons.person_page_enc` and extract optional internal fact revision signature."""
    if person_row.person_page_enc is None:
        return None, None
    raw = cipher.decrypt_json(
        dek,
        person_row.person_page_enc,
        user_id=person_row.user_id,
        table="persons",
        column="person_page_enc",
        row_id=person_row.id,
    )
    if not isinstance(raw, Mapping):
        return None, None
    payload = dict(raw)
    raw_rev = payload.pop(_PERSON_PAGE_FACT_REV_KEY, None)
    rev_sig = int(raw_rev) if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
    try:
        return PersonPage.model_validate(payload), rev_sig
    except Exception:
        return None, None


def decrypt_person_page(
    cipher: EnvelopeCipher,
    dek: bytes,
    person_row: PersonRow,
) -> PersonPage | None:
    """Decrypt `persons.person_page_enc` using canonical `(persons, person_page_enc, row.id)` AAD."""
    page, _rev = decrypt_person_page_with_fact_rev(cipher, dek, person_row)
    return page


def encrypt_person_page(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    user_id: UUID,
    person_id: UUID,
    page: PersonPage,
    fact_rev_sig: int | None = None,
) -> bytes:
    """Encrypt `PersonPage` using canonical `(persons, person_page_enc, person_id)` AAD."""
    payload = page.model_dump(mode="json")
    if fact_rev_sig is not None:
        payload[_PERSON_PAGE_FACT_REV_KEY] = int(fact_rev_sig)
    return cipher.encrypt_json(
        dek,
        payload,
        user_id=user_id,
        table="persons",
        column="person_page_enc",
        row_id=person_id,
    )


async def query_person_fact_revision_in_session(
    session: AsyncSession,
    *,
    scope: UserScope,
    person_id: UUID,
) -> tuple[datetime | None, int]:
    """Query `(latest_any_fact_ts, fact_rev_sig)` across ALL `FactRow`s for `person_id`."""
    row = (
        await session.execute(
            select(
                func.max(func.coalesce(FactRow.updated_at, FactRow.created_at)),
                func.count(FactRow.id),
                func.coalesce(func.sum(FactRow.version), 0),
            ).where(
                FactRow.user_id == scope.user_id,
                FactRow.person_id == person_id,
            )
        )
    ).one()
    latest_ts: datetime | None = row[0]
    fact_cnt = int(row[1] or 0)
    ver_sum = int(row[2] or 0)
    return latest_ts, fact_cnt * 1_000_000 + ver_sum


def is_person_facts_stale(
    *,
    existing_page: PersonPage | None,
    saved_fact_rev_sig: int | None,
    latest_any_fact_ts: datetime | None,
    current_fact_rev_sig: int,
    force_resynthesize_facts: bool = False,
    has_scrub: bool = False,
) -> bool:
    """Return True only when `FactRow` state changed after `existing_page` was saved/patched."""
    if existing_page is None or force_resynthesize_facts or has_scrub:
        return True
    if latest_any_fact_ts is not None and latest_any_fact_ts > existing_page.updated_at:
        return True
    if saved_fact_rev_sig is not None:
        return current_fact_rev_sig != saved_fact_rev_sig
    return bool(
        current_fact_rev_sig > 0
        and latest_any_fact_ts is not None
        and latest_any_fact_ts >= existing_page.updated_at
    )


def decrypt_circle_display_name(
    cipher: EnvelopeCipher,
    dek: bytes,
    circle_row: SocialCircleRow,
) -> str:
    """Decrypt `social_circles.display_name_enc` using canonical `(social_circles, display_name_enc, row.id)` AAD."""
    return cipher.decrypt_str(
        dek,
        circle_row.display_name_enc,
        user_id=circle_row.user_id,
        table="social_circles",
        column="display_name_enc",
        row_id=circle_row.id,
    )


def encrypt_circle_display_name(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    user_id: UUID,
    circle_id: UUID,
    display_name: str,
) -> bytes:
    """Encrypt circle display name using canonical `(social_circles, display_name_enc, circle_id)` AAD."""
    return cipher.encrypt_str(
        dek,
        display_name,
        user_id=user_id,
        table="social_circles",
        column="display_name_enc",
        row_id=circle_id,
    )


def decrypt_circle_page(
    cipher: EnvelopeCipher,
    dek: bytes,
    circle_row: SocialCircleRow,
) -> CirclePage | None:
    """Decrypt `social_circles.circle_page_enc` using canonical `(social_circles, circle_page_enc, row.id)` AAD."""
    if circle_row.circle_page_enc is None:
        return None
    raw = cipher.decrypt_json(
        dek,
        circle_row.circle_page_enc,
        user_id=circle_row.user_id,
        table="social_circles",
        column="circle_page_enc",
        row_id=circle_row.id,
    )
    if not isinstance(raw, Mapping):
        return None
    try:
        return CirclePage.model_validate(dict(raw))
    except Exception:
        return None


def encrypt_circle_page(
    cipher: EnvelopeCipher,
    dek: bytes,
    *,
    user_id: UUID,
    circle_id: UUID,
    page: CirclePage,
) -> bytes:
    """Encrypt `CirclePage` using canonical `(social_circles, circle_page_enc, circle_id)` AAD."""
    return cipher.encrypt_json(
        dek,
        page.model_dump(mode="json"),
        user_id=user_id,
        table="social_circles",
        column="circle_page_enc",
        row_id=circle_id,
    )


def _format_episode_summary(title: str, body: str) -> str:
    clean_t = re.sub(
        r"^(?:日常事件记录|日常随手记|随手记录)[：:]\s*", "", " ".join(title.split()).strip()
    ).strip()
    clean_b = re.sub(
        r"^(?:日常事件记录|日常随手记|随手记录)[：:]\s*", "", " ".join(body.split()).strip()
    ).strip()
    stem_t = clean_t.rstrip("….·。，,：: ").strip()
    if clean_t and clean_b:
        if clean_t in clean_b or (stem_t and (clean_b.startswith(stem_t) or stem_t in clean_b)):
            combined = clean_b
        else:
            combined = f"{clean_t}：{clean_b}"
    else:
        combined = clean_b or clean_t
    return combined[:140]


async def load_surviving_person_records_in_session(
    session: AsyncSession,
    *,
    scope: UserScope,
    person_id: UUID,
) -> list[RecordRow]:
    """Load confirmed/unflagged, non-deleted, non-held first-hand `RecordRow`s for `person_id`."""
    has_any_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == scope.user_id,
            FactRow.record_id == RecordRow.id,
        )
    )
    has_active_confirmed_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == scope.user_id,
            FactRow.person_id == person_id,
            FactRow.record_id == RecordRow.id,
            FactRow.status == FactStatus.CONFIRMED.value,
            FactRow.invalid_at.is_(None),
        )
    )
    rows = (
        await session.scalars(
            select(RecordRow)
            .where(
                RecordRow.user_id == scope.user_id,
                RecordRow.person_id == person_id,
                RecordRow.deleted_at.is_(None),
                RecordRow.review_state != RecordReviewState.HELD.value,
                or_(~has_any_fact, has_active_confirmed_fact),
            )
            .order_by(
                RecordRow.happened_on.desc().nulls_last(),
                RecordRow.created_at.desc(),
                RecordRow.id.desc(),
            )
        )
    ).all()
    return list(rows)


async def _prune_or_load_peer_card_for_person(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
    person_row: PersonRow,
    surviving_record_ids: AbstractSet[str],
    now: datetime,
    allow_mutate: bool,
    scrub_matcher: ForgetScrubMatcher | None = None,
) -> PeerRepresentationCard | None:
    b64_ct = (person_row.visual_tokens or {}).get(_PEER_CARD_VISUAL_FIELD)
    if not isinstance(b64_ct, str) or not b64_ct:
        return None
    try:
        loaded = await load_encrypted_peer_card(
            session,
            scope=scope,
            person_id=person_row.id,
            dek=dek,
            cipher=cipher,
        )
    except Exception:
        loaded = None
    if loaded is None:
        return None

    canonical_allowed = {_canonical_rec_tag(rid) for rid in surviving_record_ids if rid}
    has_matcher = scrub_matcher is not None and not scrub_matcher.is_empty

    contrasts = _prune_claims_to_allowed_records(
        loaded.behavioral_contrasts,
        allowed_canonical_ids=canonical_allowed,
    )
    needs = _prune_claims_to_allowed_records(
        loaded.unspoken_needs,
        allowed_canonical_ids=canonical_allowed,
    )
    mines = _prune_claims_to_allowed_records(
        loaded.landmines,
        allowed_canonical_ids=canonical_allowed,
    )
    if has_matcher and scrub_matcher is not None:
        if scrub_matcher.matches_text(loaded.surface_persona):
            if allow_mutate:
                updated_tokens = dict(person_row.visual_tokens or {})
                updated_tokens.pop(_PEER_CARD_VISUAL_FIELD, None)
                person_row.visual_tokens = updated_tokens
            return None
        contrasts = tuple(c for c in contrasts if not scrub_matcher.matches_text(c.claim))
        needs = tuple(c for c in needs if not scrub_matcher.matches_text(c.claim))
        mines = tuple(c for c in mines if not scrub_matcher.matches_text(c.claim))

    pruned = loaded.model_copy(
        update={
            "behavioral_contrasts": contrasts,
            "unspoken_needs": needs,
            "landmines": mines,
            "person_id": str(person_row.id),
        }
    )
    if len(surviving_record_ids) < 2 and not contrasts and not needs and not mines:
        if allow_mutate:
            updated_tokens = dict(person_row.visual_tokens or {})
            updated_tokens.pop(_PEER_CARD_VISUAL_FIELD, None)
            person_row.visual_tokens = updated_tokens
        return None

    if allow_mutate and pruned != loaded:
        try:
            return await save_encrypted_peer_card(
                session,
                scope=scope,
                person_id=person_row.id,
                dek=dek,
                cipher=cipher,
                card=pruned,
                allowed_person_record_ids=surviving_record_ids,
                now=now,
            )
        except PeerCardValidationError:
            updated_tokens = dict(person_row.visual_tokens or {})
            updated_tokens.pop(_PEER_CARD_VISUAL_FIELD, None)
            person_row.visual_tokens = updated_tokens
            return None
    return pruned


async def synthesize_current_person_page_in_session(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
    person_row: PersonRow,
    now: datetime,
    existing_page: PersonPage | None = None,
    scrub_phrases: Sequence[str] = (),
    scrub_matcher: ForgetScrubMatcher | None = None,
    force_resynthesize_facts: bool = False,
    allow_mutate_peer_card: bool = False,
    latest_cursor_seq: int | None = None,
) -> tuple[PersonPage, int, bool]:
    """Synthesize deterministic `PersonPage` from current surviving records/facts and report staleness."""
    person_name = decrypt_person_display_name(cipher, dek, person_row).strip() or "这位朋友"
    role_tag = decrypt_person_role_tag(cipher, dek, person_row).strip()
    tier = Tier.from_any(person_row.tier)

    rec_rows = await load_surviving_person_records_in_session(
        session,
        scope=scope,
        person_id=person_row.id,
    )
    episodes: list[RawEpisodeBullet] = []
    surviving_rec_id_strs: set[str] = set()
    latest_record_ts: datetime | None = None
    for rec in rec_rows:
        rec_ts = rec.updated_at or rec.created_at
        if rec_ts is not None and (latest_record_ts is None or rec_ts > latest_record_ts):
            latest_record_ts = rec_ts
        title, body, _snip = decrypt_record_fields(cipher, dek, rec)
        summary = _format_episode_summary(title, body)
        if not summary:
            continue
        happened = rec.happened_on.isoformat() if rec.happened_on is not None else ""
        rec_id_str = str(rec.id)
        surviving_rec_id_strs.add(rec_id_str)
        episodes.append(
            RawEpisodeBullet(
                record_id=rec_id_str,
                happened_on=happened,
                kind=rec.kind,
                summary=summary,
            )
        )

    latest_any_fact_ts, current_fact_rev_sig = await query_person_fact_revision_in_session(
        session,
        scope=scope,
        person_id=person_row.id,
    )

    fact_stmt = (
        select(FactRow, RecordRow)
        .outerjoin(
            RecordRow,
            and_(
                FactRow.record_id == RecordRow.id,
                RecordRow.user_id == scope.user_id,
            ),
        )
        .where(
            FactRow.user_id == scope.user_id,
            FactRow.person_id == person_row.id,
            FactRow.status == FactStatus.CONFIRMED.value,
            FactRow.invalid_at.is_(None),
            or_(
                FactRow.record_id.is_(None),
                and_(
                    RecordRow.id.is_not(None),
                    RecordRow.deleted_at.is_(None),
                    RecordRow.review_state != RecordReviewState.HELD.value,
                ),
            ),
        )
        .order_by(FactRow.created_at.desc(), FactRow.id.desc())
    )
    fact_pairs = (await session.execute(fact_stmt)).all()
    practical_notes: list[str] = []
    for frow, _rrow in fact_pairs:
        ftype = FactType(frow.type)
        content = decrypt_fact_content(cipher, dek, frow).strip()
        if not content:
            continue
        if is_practical_note_fact_type(ftype):
            if frow.trigger_date is not None and frow.trigger_date.isoformat() not in content:
                practical_notes.append(f"{content}（{frow.trigger_date.isoformat()}）")
            else:
                practical_notes.append(content)

    decrypted_page, saved_fact_rev_sig = decrypt_person_page_with_fact_rev(cipher, dek, person_row)
    loaded_existing = existing_page if existing_page is not None else decrypted_page
    effective_matcher = scrub_matcher or (
        ForgetScrubMatcher.from_phrases(scrub_phrases) if scrub_phrases else None
    )
    has_scrub = effective_matcher is not None and not effective_matcher.is_empty
    scrubbed_existing = loaded_existing
    pins_scrubbed = False
    gaps_scrubbed = False
    if scrubbed_existing is not None and has_scrub and effective_matcher is not None:
        filtered_pins = tuple(
            pin
            for pin in scrubbed_existing.user_pinned_overrides
            if not effective_matcher.matches_text(pin)
        )
        filtered_gaps = tuple(
            gap
            for gap in scrubbed_existing.epistemic_gaps
            if not effective_matcher.matches_text(gap)
        )
        page_updates: dict[str, object] = {}
        if filtered_pins != scrubbed_existing.user_pinned_overrides:
            pins_scrubbed = True
            page_updates["user_pinned_overrides"] = filtered_pins
        if filtered_gaps != scrubbed_existing.epistemic_gaps:
            gaps_scrubbed = True
            page_updates["epistemic_gaps"] = filtered_gaps
        if page_updates:
            scrubbed_existing = scrubbed_existing.model_copy(update=page_updates)

    base_facts_stale = is_person_facts_stale(
        existing_page=loaded_existing,
        saved_fact_rev_sig=saved_fact_rev_sig,
        latest_any_fact_ts=latest_any_fact_ts,
        current_fact_rev_sig=current_fact_rev_sig,
        force_resynthesize_facts=force_resynthesize_facts,
        has_scrub=False,
    )
    raw_notes_source: Sequence[str] = (
        loaded_existing.practical_notes
        if (loaded_existing is not None and not base_facts_stale)
        else practical_notes
    )
    if has_scrub and effective_matcher is not None:
        effective_practical_notes: Sequence[str] = [
            note for note in raw_notes_source if not effective_matcher.matches_text(note)
        ]
    else:
        effective_practical_notes = raw_notes_source
    facts_stale = base_facts_stale or (
        loaded_existing is not None
        and tuple(effective_practical_notes) != loaded_existing.practical_notes
    )

    peer_card = await _prune_or_load_peer_card_for_person(
        session,
        cipher=cipher,
        dek=dek,
        scope=scope,
        person_row=person_row,
        surviving_record_ids=surviving_rec_id_strs,
        now=now,
        allow_mutate=allow_mutate_peer_card,
        scrub_matcher=effective_matcher,
    )

    resolved_cursor = (
        latest_cursor_seq
        if latest_cursor_seq is not None
        else max(1, person_row.person_page_cursor_seq)
    )
    candidate = synthesize_deterministic_person_page(
        person_id=str(person_row.id),
        person_name=person_name,
        role_tag=role_tag,
        tier=tier,
        episodes=episodes,
        practical_notes=effective_practical_notes,
        peer_card=peer_card,
        existing_page=scrubbed_existing,
        latest_cursor_seq=resolved_cursor,
        now=now,
    )

    is_stale = False
    if (
        loaded_existing is None
        or pins_scrubbed
        or gaps_scrubbed
        or has_scrub
        or force_resynthesize_facts
    ):
        is_stale = True
    elif (
        candidate.shared_milestones != loaded_existing.shared_milestones
        or candidate.peer_card != loaded_existing.peer_card
    ):
        is_stale = True
    elif facts_stale and candidate.practical_notes != loaded_existing.practical_notes:
        is_stale = True
    elif latest_record_ts is not None and latest_record_ts > loaded_existing.updated_at:
        is_stale = True

    return candidate, len(rec_rows), is_stale


async def rebuild_person_living_page_in_session(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
    person_row: PersonRow,
    now: datetime,
    bump_cursor: bool = False,
    scrub_phrases: Sequence[str] = (),
    scrub_matcher: ForgetScrubMatcher | None = None,
    force_resynthesize_facts: bool = False,
) -> tuple[PersonPage, int]:
    """Deterministically rebuild and persist `PersonRow.person_page_enc` from surviving records & facts."""
    _ = bump_cursor  # cursor_seq advances monotonically on every persisted rebuild
    next_cursor = max(1, person_row.person_page_cursor_seq + 1)
    _latest_ts, current_fact_rev_sig = await query_person_fact_revision_in_session(
        session,
        scope=scope,
        person_id=person_row.id,
    )
    rebuilt, record_count, _stale = await synthesize_current_person_page_in_session(
        session,
        cipher=cipher,
        dek=dek,
        scope=scope,
        person_row=person_row,
        now=now,
        scrub_phrases=scrub_phrases,
        scrub_matcher=scrub_matcher,
        force_resynthesize_facts=force_resynthesize_facts,
        allow_mutate_peer_card=True,
        latest_cursor_seq=next_cursor,
    )
    person_row.person_page_enc = encrypt_person_page(
        cipher,
        dek,
        user_id=scope.user_id,
        person_id=person_row.id,
        page=rebuilt,
        fact_rev_sig=current_fact_rev_sig,
    )
    person_row.person_page_cursor_seq = next_cursor
    person_row.updated_at = now
    await session.flush()
    return rebuilt, record_count


@dataclass(frozen=True, slots=True)
class CircleCorpusSnapshot:
    """In-RAM snapshot of active contacts and co-mentioned episodes for `CirclePage` synthesis."""

    member_tiers: dict[str, Tier]
    member_names: dict[str, str]
    active_person_ids: frozenset[UUID]
    shared_episodes: tuple[tuple[RawEpisodeBullet, frozenset[str]], ...]
    total_record_count: int


async def load_circle_corpus_snapshot_in_session(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
) -> CircleCorpusSnapshot:
    """Load active persons, aliases, and multi-person co-mention episodes for `scope.user_id`."""
    person_rows = list(
        (
            await session.scalars(
                select(PersonRow)
                .where(
                    PersonRow.user_id == scope.user_id,
                    PersonRow.deleted_at.is_(None),
                    PersonRow.state != PersonState.ARCHIVED.value,
                    PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                )
                .order_by(PersonRow.rank.asc(), PersonRow.id.asc())
            )
        ).all()
    )
    if not person_rows:
        return CircleCorpusSnapshot(
            member_tiers={},
            member_names={},
            active_person_ids=frozenset(),
            shared_episodes=(),
            total_record_count=0,
        )

    active_pids = [p.id for p in person_rows]
    non_silver_pids = [p.id for p in person_rows if Tier.from_any(p.tier) is not Tier.SILVER]
    silver_pid_strs = {str(p.id) for p in person_rows if Tier.from_any(p.tier) is Tier.SILVER}
    active_pid_set = frozenset(non_silver_pids)
    member_tiers: dict[str, Tier] = {}
    member_names: dict[str, str] = {}
    alias_map: dict[str, tuple[str, ...]] = {}

    for prow in person_rows:
        pid_str = str(prow.id)
        ptier = Tier.from_any(prow.tier)
        member_tiers[pid_str] = ptier
        pname = decrypt_person_display_name(cipher, dek, prow).strip()
        member_names[pid_str] = pname or "好友"
        if len(pname) >= 2:
            existing = alias_map.get(pname, ())
            alias_map[pname] = tuple(dict.fromkeys([*existing, pid_str]))

    if not non_silver_pids:
        return CircleCorpusSnapshot(
            member_tiers=member_tiers,
            member_names=member_names,
            active_person_ids=frozenset(),
            shared_episodes=(),
            total_record_count=0,
        )

    alias_rows = (
        await session.scalars(
            select(PersonAliasRow).where(
                PersonAliasRow.user_id == scope.user_id,
                PersonAliasRow.person_id.in_(active_pids),
            )
        )
    ).all()
    for arow in alias_rows:
        alias_txt = cipher.decrypt_str(
            dek,
            arow.alias_enc,
            user_id=scope.user_id,
            table="person_aliases",
            column="alias_enc",
            row_id=arow.id,
        ).strip()
        if len(alias_txt) >= 2:
            pid_str = str(arow.person_id)
            existing = alias_map.get(alias_txt, ())
            alias_map[alias_txt] = tuple(dict.fromkeys([*existing, pid_str]))

    automaton, patterns, alias_to_pids = build_person_alias_automaton(alias_map)

    has_any_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == scope.user_id,
            FactRow.record_id == RecordRow.id,
        )
    )
    has_active_confirmed_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == scope.user_id,
            FactRow.record_id == RecordRow.id,
            FactRow.status == FactStatus.CONFIRMED.value,
            FactRow.invalid_at.is_(None),
        )
    )
    # Hard Silver Shield boundary: NEVER load Tier.SILVER records into circle aggregation
    rec_rows = list(
        (
            await session.scalars(
                select(RecordRow)
                .where(
                    RecordRow.user_id == scope.user_id,
                    RecordRow.person_id.in_(non_silver_pids),
                    RecordRow.deleted_at.is_(None),
                    RecordRow.review_state != RecordReviewState.HELD.value,
                    or_(~has_any_fact, has_active_confirmed_fact),
                )
                .order_by(
                    RecordRow.happened_on.desc().nulls_last(),
                    RecordRow.created_at.desc(),
                    RecordRow.id.desc(),
                )
            )
        ).all()
    )

    capture_participants: dict[UUID, set[str]] = {}
    for rec in rec_rows:
        if rec.capture_id is not None:
            capture_participants.setdefault(rec.capture_id, set()).add(str(rec.person_id))

    episodes: list[tuple[RawEpisodeBullet, frozenset[str]]] = []
    for rec in rec_rows:
        owner_pid_str = str(rec.person_id)
        if owner_pid_str in silver_pid_strs:
            continue
        title, body, _snip = decrypt_record_fields(cipher, dek, rec)
        summary = _format_episode_summary(title, body)
        if not summary:
            continue
        participants: set[str] = {owner_pid_str}
        if rec.capture_id is not None:
            participants.update(capture_participants.get(rec.capture_id, set()))
        if automaton is not None and patterns:
            combined_text = f"{title} {body}"
            for pat_idx, _s, _e in automaton.find_matches_as_indexes(combined_text):
                matched_alias = patterns[pat_idx]
                for target_pid in alias_to_pids.get(matched_alias, ()):
                    participants.add(target_pid)
        if participants & silver_pid_strs:
            continue
        happened = rec.happened_on.isoformat() if rec.happened_on is not None else ""
        episodes.append(
            (
                RawEpisodeBullet(
                    record_id=str(rec.id),
                    happened_on=happened,
                    kind=rec.kind,
                    summary=summary,
                ),
                frozenset(participants),
            )
        )

    return CircleCorpusSnapshot(
        member_tiers=member_tiers,
        member_names=member_names,
        active_person_ids=active_pid_set,
        shared_episodes=tuple(episodes),
        total_record_count=len(rec_rows),
    )


def synthesize_current_circle_page_in_ram(
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    circle_row: SocialCircleRow,
    existing_page: CirclePage | None,
    corpus: CircleCorpusSnapshot,
    now: datetime,
) -> tuple[CirclePage, bool]:
    """Synthesize deterministic `CirclePage` in-RAM and detect whether `existing_page` is stale."""
    display_name = decrypt_circle_display_name(cipher, dek, circle_row).strip() or circle_row.slug
    surviving_member_uuids = [
        pid for pid in circle_row.member_person_ids if pid in corpus.active_person_ids
    ]
    member_id_strs = [str(pid) for pid in surviving_member_uuids]
    cursor_val = (
        existing_page.source_cursor_seq
        if existing_page is not None
        else max(1, circle_row.source_cursor_seq)
    )
    candidate = synthesize_deterministic_circle_page(
        circle_id=str(circle_row.id),
        slug=circle_row.slug,
        display_name=display_name,
        member_person_ids=member_id_strs,
        member_tiers=corpus.member_tiers,
        shared_episodes=corpus.shared_episodes,
        existing_page=existing_page,
        latest_cursor_seq=cursor_val,
        now=existing_page.updated_at if existing_page is not None else now,
    )
    if existing_page is None:
        return candidate, True
    is_stale = (
        tuple(member_id_strs) != existing_page.member_person_ids
        or candidate.shared_episodes != existing_page.shared_episodes
        or candidate.group_dynamics != existing_page.group_dynamics
        or candidate.circle_vibe != existing_page.circle_vibe
        or candidate.display_name != existing_page.display_name
    )
    return candidate, is_stale


async def rebuild_circle_living_page_in_session(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
    circle_row: SocialCircleRow,
    now: datetime,
    corpus: CircleCorpusSnapshot | None = None,
    bump_cursor: bool = False,
    scrub_phrases: Sequence[str] = (),
    scrub_matcher: ForgetScrubMatcher | None = None,
) -> CirclePage:
    """Deterministically rebuild and persist `SocialCircleRow.circle_page_enc`."""
    _ = bump_cursor
    snap = corpus or await load_circle_corpus_snapshot_in_session(
        session,
        cipher=cipher,
        dek=dek,
        scope=scope,
    )
    raw_decrypted_name = decrypt_circle_display_name(cipher, dek, circle_row).strip()
    display_name = raw_decrypted_name or circle_row.slug
    existing_page = decrypt_circle_page(cipher, dek, circle_row)

    surviving_member_uuids = [
        pid for pid in circle_row.member_person_ids if pid in snap.active_person_ids
    ]
    if surviving_member_uuids != list(circle_row.member_person_ids):
        circle_row.member_person_ids = surviving_member_uuids

    effective_matcher = scrub_matcher or (
        ForgetScrubMatcher.from_phrases(scrub_phrases) if scrub_phrases else None
    )
    has_matcher = effective_matcher is not None and not effective_matcher.is_empty
    name_matches_scrub = bool(
        has_matcher
        and effective_matcher is not None
        and (
            effective_matcher.matches_text(display_name)
            or (
                existing_page is not None
                and effective_matcher.matches_text(existing_page.display_name)
            )
        )
    )
    if name_matches_scrub:
        member_labels = [
            snap.member_names.get(str(pid), "好友") for pid in surviving_member_uuids[:3]
        ]
        display_name = f"{'、'.join(member_labels)}的小圈子" if member_labels else "好友小圈子"

    if existing_page is not None and has_matcher and effective_matcher is not None:
        kept_locks: list[str] = []
        for field_key in existing_page.user_locked_fields:
            if field_key == "circle_vibe" and effective_matcher.matches_text(
                existing_page.circle_vibe
            ):
                continue
            if field_key == "display_name" and name_matches_scrub:
                continue
            kept_locks.append(field_key)
        page_updates: dict[str, object] = {"user_locked_fields": tuple(kept_locks)}
        if name_matches_scrub:
            page_updates["display_name"] = display_name
        existing_page = existing_page.model_copy(update=page_updates)

    member_id_strs = [str(pid) for pid in surviving_member_uuids]
    next_cursor = max(1, circle_row.source_cursor_seq + 1)
    rebuilt = synthesize_deterministic_circle_page(
        circle_id=str(circle_row.id),
        slug=circle_row.slug,
        display_name=display_name,
        member_person_ids=member_id_strs,
        member_tiers=snap.member_tiers,
        shared_episodes=snap.shared_episodes,
        existing_page=existing_page,
        latest_cursor_seq=next_cursor,
        now=now,
    )
    if rebuilt.display_name != raw_decrypted_name:
        circle_row.display_name_enc = encrypt_circle_display_name(
            cipher,
            dek,
            user_id=scope.user_id,
            circle_id=circle_row.id,
            display_name=rebuilt.display_name,
        )
    circle_row.circle_page_enc = encrypt_circle_page(
        cipher,
        dek,
        user_id=scope.user_id,
        circle_id=circle_row.id,
        page=rebuilt,
    )
    circle_row.source_cursor_seq = next_cursor
    circle_row.updated_at = now
    await session.flush()
    return rebuilt


def _matches_topic_query(
    *,
    clean_topic: str,
    topic_tokens: Sequence[str],
    text: str,
    retriever: EphemeralHybridRetriever,
    searchable_text: str | None = None,
    topic_date_spans: Sequence[_ExplicitDateSpan] | None = None,
) -> bool:
    eff_searchable = searchable_text if searchable_text is not None else text
    if not clean_topic or not eff_searchable.strip():
        return False
    lowered_text = text.lower()
    lowered_searchable = eff_searchable.lower()
    lowered_topic = clean_topic.lower()
    if _explicit_phrase_matches_in_text(
        lowered_topic,
        lowered_searchable,
        low_content=lowered_text,
    ):
        return True
    if not text.strip() or not topic_tokens:
        return False
    spans = (
        topic_date_spans
        if topic_date_spans is not None
        else _extract_explicit_date_spans(clean_topic)
    )
    if spans and not _all_date_spans_match(spans, lowered_searchable):
        return False
    uniq_tokens = [tok for tok in dict.fromkeys(topic_tokens) if _is_nontrivial_scrub_phrase(tok)]
    if not uniq_tokens:
        return False
    matched_tok_count = sum(1 for tok in uniq_tokens if _term_matches_in_text(tok, lowered_text))
    required_overlap = len(uniq_tokens) if len(uniq_tokens) <= 2 else (len(uniq_tokens) + 1) // 2
    if matched_tok_count < required_overlap:
        return False
    scores = retriever.score_bm25_plus_texts(uniq_tokens, [text])
    return bool(scores and scores[0] >= _TOPIC_BM25_PRECISION_THRESHOLD)


def _extract_distinctive_secret_terms(
    texts: Sequence[str],
    *,
    excluded_person_names: AbstractSet[str],
) -> tuple[str, ...]:
    excluded_low = {n.strip().lower() for n in excluded_person_names if n.strip()}
    terms: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        for tok in tokenize_words_for_provenance_scrub(raw):
            clean_tok = tok.strip().lower()
            if not _is_nontrivial_scrub_phrase(clean_tok) or clean_tok in excluded_low:
                continue
            if clean_tok not in seen:
                seen.add(clean_tok)
                terms.append(clean_tok)
    return tuple(terms)


def _extract_uuid_or_none(raw: str) -> UUID | None:
    cleaned = raw.strip().strip("[]").removeprefix("rec_")
    try:
        return UUID(cleaned)
    except ValueError:
        return None


def _person_page_references_forgotten(
    page: PersonPage,
    *,
    matched_record_id_set: AbstractSet[UUID],
    scrub_matcher: ForgetScrubMatcher,
) -> bool:
    for ms in page.shared_milestones:
        ms_uid = _extract_uuid_or_none(ms.record_id)
        if ms_uid is not None and ms_uid in matched_record_id_set:
            return True
        if scrub_matcher.matches_text(ms.summary):
            return True

    if page.peer_card is not None:
        pcard = page.peer_card
        if scrub_matcher.matches_text(pcard.surface_persona):
            return True
        for claim in (
            *pcard.behavioral_contrasts,
            *pcard.unspoken_needs,
            *pcard.landmines,
        ):
            if scrub_matcher.matches_text(claim.claim):
                return True
            for ev in claim.evidence_record_ids:
                ev_uid = _extract_uuid_or_none(ev)
                if ev_uid is not None and ev_uid in matched_record_id_set:
                    return True

    if scrub_matcher.matches_text(page.relationship_arc):
        return True
    if any(scrub_matcher.matches_text(pin) for pin in page.user_pinned_overrides):
        return True
    if any(scrub_matcher.matches_text(gap) for gap in page.epistemic_gaps):
        return True
    return any(scrub_matcher.matches_text(note) for note in page.practical_notes)


def _circle_page_references_forgotten(
    raw_display_name: str,
    page: CirclePage | None,
    *,
    matched_record_id_set: AbstractSet[UUID],
    scrub_matcher: ForgetScrubMatcher,
) -> bool:
    if scrub_matcher.matches_text(raw_display_name):
        return True
    if page is None:
        return False
    if scrub_matcher.matches_text(page.display_name) or scrub_matcher.matches_text(
        page.circle_vibe
    ):
        return True
    for ep in page.shared_episodes:
        ep_uid = _extract_uuid_or_none(ep.record_id)
        if ep_uid is not None and ep_uid in matched_record_id_set:
            return True
        if scrub_matcher.matches_text(ep.summary):
            return True
    for dyn in page.group_dynamics:
        if scrub_matcher.matches_text(dyn.claim):
            return True
        for ev in dyn.evidence_record_ids:
            ev_uid = _extract_uuid_or_none(ev)
            if ev_uid is not None and ev_uid in matched_record_id_set:
                return True
    return False


async def scrub_forgotten_provenance_in_session(
    session: AsyncSession,
    *,
    cipher: EnvelopeCipher,
    dek: bytes,
    scope: UserScope,
    record_ids: Sequence[UUID] = (),
    fact_ids: Sequence[UUID] = (),
    topic_query: str | None = None,
    scoped_person_id: UUID | None = None,
    delete_chat_messages: bool = False,
    dry_run: bool = False,
    hard_scrub_ciphertexts: bool = True,
    now: datetime,
) -> ForgetProvenanceStats:
    """Atomically scrub forgotten records/facts/topics across records, facts, chat, summaries, pages & sparks."""
    uid = scope.user_id
    clean_topic = (topic_query or "").strip()
    topic_tokens = tokenize_for_ephemeral_search(clean_topic) if clean_topic else []
    uniq_q_toks = [t for t in dict.fromkeys(topic_tokens) if _is_nontrivial_scrub_phrase(t)]
    topic_date_spans = _extract_explicit_date_spans(clean_topic) if clean_topic else ()
    retriever = EphemeralHybridRetriever()

    # Load user's persons & aliases to map display names & active rows
    person_rows = list(
        (
            await session.scalars(
                select(PersonRow).where(
                    PersonRow.user_id == uid,
                    PersonRow.deleted_at.is_(None),
                    PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                )
            )
        ).all()
    )
    person_by_id: dict[UUID, PersonRow] = {p.id: p for p in person_rows}
    person_names: dict[UUID, str] = {
        p.id: decrypt_person_display_name(cipher, dek, p).strip() for p in person_rows
    }
    excluded_name_set: set[str] = {n for n in person_names.values() if n}
    if person_rows:
        alias_rows = (
            await session.scalars(
                select(PersonAliasRow).where(
                    PersonAliasRow.user_id == uid,
                    PersonAliasRow.person_id.in_(list(person_by_id.keys())),
                )
            )
        ).all()
        for arow in alias_rows:
            alias_txt = cipher.decrypt_str(
                dek,
                arow.alias_enc,
                user_id=uid,
                table="person_aliases",
                column="alias_enc",
                row_id=arow.id,
            ).strip()
            if alias_txt:
                excluded_name_set.add(alias_txt)

    matched_record_rows: dict[UUID, RecordRow] = {}
    matched_fact_rows: dict[UUID, FactRow] = {}
    forgotten_titles: list[str] = []
    forgotten_fact_texts: list[str] = []
    forgotten_texts: list[str] = []
    matched_snippets: list[str] = []

    def _register_snippet(text: str) -> None:
        compact = " ".join(text.split()).strip()
        if compact:
            snip = compact[:96]
            if snip not in matched_snippets and len(matched_snippets) < 20:
                matched_snippets.append(snip)

    # 1a. Explicit record_ids
    explicit_rids = list(dict.fromkeys(record_ids))
    if explicit_rids:
        r_stmt = select(RecordRow).where(
            RecordRow.user_id == uid,
            RecordRow.id.in_(explicit_rids),
        )
        if scoped_person_id is not None:
            r_stmt = r_stmt.where(RecordRow.person_id == scoped_person_id)
        for rec in (await session.scalars(r_stmt)).all():
            matched_record_rows[rec.id] = rec

    # 1b. Explicit fact_ids
    explicit_fids = list(dict.fromkeys(fact_ids))
    if explicit_fids:
        f_stmt = select(FactRow).where(
            FactRow.user_id == uid,
            FactRow.id.in_(explicit_fids),
        )
        if scoped_person_id is not None:
            f_stmt = f_stmt.where(FactRow.person_id == scoped_person_id)
        for frow in (await session.scalars(f_stmt)).all():
            matched_fact_rows[frow.id] = frow

    # 1c. Topic query scan over active RecordRows & FactRows
    if clean_topic:
        cand_rec_stmt = select(RecordRow).where(
            RecordRow.user_id == uid,
            RecordRow.deleted_at.is_(None),
        )
        if scoped_person_id is not None:
            cand_rec_stmt = cand_rec_stmt.where(RecordRow.person_id == scoped_person_id)
        cand_recs = list((await session.scalars(cand_rec_stmt)).all())

        # Score candidate corpus with EphemeralHybridRetriever BM25+ as well as exact phrase/date match
        rec_slices: list[DecryptedMemorySlice] = []
        rec_by_str_id: dict[str, tuple[RecordRow, str, str, str]] = {}
        low_clean_topic = clean_topic.lower()
        for rec in cand_recs:
            title, body, _snip = decrypt_record_fields(cipher, dek, rec)
            combined = f"{title} {body}".strip()
            low_combined = combined.lower()
            rec_searchable = (
                f"{combined} {_format_date_searchable_aliases(rec.happened_on)}".strip()
            )
            low_rec_searchable = rec_searchable.lower()
            rec_by_str_id[str(rec.id)] = (rec, title, body, low_rec_searchable)
            if _explicit_phrase_matches_in_text(
                low_clean_topic,
                low_rec_searchable,
                low_content=low_combined,
            ):
                matched_record_rows[rec.id] = rec
            elif combined:
                rec_slices.append(
                    DecryptedMemorySlice(
                        record_id=str(rec.id),
                        person_id=str(rec.person_id),
                        person_name=person_names.get(rec.person_id, ""),
                        text=combined,
                    )
                )

        if rec_slices and uniq_q_toks:
            bm25_query = " ".join(uniq_q_toks)
            ranked_hits = retriever.rank_across_circle(
                bm25_query, rec_slices, top_k=max(len(rec_slices), 1)
            )
            req_overlap = len(uniq_q_toks) if len(uniq_q_toks) <= 2 else (len(uniq_q_toks) + 1) // 2
            for hit in ranked_hits:
                if hit.bm25_rollup_score < _TOPIC_BM25_PRECISION_THRESHOLD:
                    continue
                rec_tuple = rec_by_str_id.get(str(hit.slice.record_id))
                if rec_tuple is None:
                    continue
                if topic_date_spans and not _all_date_spans_match(topic_date_spans, rec_tuple[3]):
                    continue
                low_doc = hit.slice.text.lower()
                if sum(1 for t in uniq_q_toks if _term_matches_in_text(t, low_doc)) < req_overlap:
                    continue
                matched_record_rows[rec_tuple[0].id] = rec_tuple[0]

        cand_fact_stmt = select(FactRow).where(
            FactRow.user_id == uid,
            FactRow.status != FactStatus.REJECTED.value,
            FactRow.invalid_at.is_(None),
        )
        if scoped_person_id is not None:
            cand_fact_stmt = cand_fact_stmt.where(FactRow.person_id == scoped_person_id)
        for frow in (await session.scalars(cand_fact_stmt)).all():
            f_content = decrypt_fact_content(cipher, dek, frow)
            fact_searchable = (
                f"{f_content} {_format_date_searchable_aliases(frow.trigger_date)}".strip()
            )
            if _matches_topic_query(
                clean_topic=clean_topic,
                topic_tokens=topic_tokens,
                text=f_content,
                searchable_text=fact_searchable,
                topic_date_spans=topic_date_spans,
                retriever=retriever,
            ):
                matched_fact_rows[frow.id] = frow

    # 1d. Cascade from matched records -> linked FactRows
    if matched_record_rows:
        linked_facts = (
            await session.scalars(
                select(FactRow).where(
                    FactRow.user_id == uid,
                    FactRow.record_id.in_(list(matched_record_rows.keys())),
                )
            )
        ).all()
        for lfrow in linked_facts:
            matched_fact_rows[lfrow.id] = lfrow

    # Collect decrypted texts & affected persons from matched records and facts
    affected_person_ids: set[UUID] = set()
    if scoped_person_id is not None and scoped_person_id in person_by_id:
        affected_person_ids.add(scoped_person_id)

    for rec in matched_record_rows.values():
        if rec.person_id in person_by_id:
            affected_person_ids.add(rec.person_id)
        r_title, r_body, _r_snip = decrypt_record_fields(cipher, dek, rec)
        if r_title.strip():
            forgotten_titles.append(r_title.strip())
        combined_rec = f"{r_title} {r_body}".strip()
        if combined_rec:
            forgotten_texts.append(combined_rec)
            _register_snippet(combined_rec)

    for frow in matched_fact_rows.values():
        if frow.person_id is not None and frow.person_id in person_by_id:
            affected_person_ids.add(frow.person_id)
        f_txt = decrypt_fact_content(cipher, dek, frow).strip()
        if f_txt:
            forgotten_fact_texts.append(f_txt)
            forgotten_texts.append(f_txt)
            _register_snippet(f_txt)

    if clean_topic:
        forgotten_texts.append(clean_topic)

    matched_record_id_set = set(matched_record_rows.keys())
    matched_fact_id_set = set(matched_fact_rows.keys())
    matched_id_strings = {str(rid).lower() for rid in matched_record_id_set} | {
        str(fid).lower() for fid in matched_fact_id_set
    }
    distinctive_terms = _extract_distinctive_secret_terms(
        forgotten_texts,
        excluded_person_names=excluded_name_set,
    )

    # Collect tokens present in surviving (non-forgotten) records/facts (including happened_on dates)
    surviving_terms: set[str] = set()
    rec_has_any_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == uid,
            FactRow.record_id == RecordRow.id,
        )
    )
    surviving_fact_predicates = [
        FactRow.user_id == uid,
        FactRow.record_id == RecordRow.id,
        FactRow.status == FactStatus.CONFIRMED.value,
        FactRow.invalid_at.is_(None),
    ]
    if matched_fact_id_set:
        surviving_fact_predicates.append(FactRow.id.not_in(list(matched_fact_id_set)))
    rec_has_surviving_fact = exists(select(FactRow.id).where(*surviving_fact_predicates))

    surviving_rec_stmt = select(RecordRow).where(
        RecordRow.user_id == uid,
        RecordRow.deleted_at.is_(None),
        RecordRow.review_state != RecordReviewState.HELD.value,
        or_(~rec_has_any_fact, rec_has_surviving_fact),
    )
    if matched_record_id_set:
        surviving_rec_stmt = surviving_rec_stmt.where(
            RecordRow.id.not_in(list(matched_record_id_set))
        )
    for srec in (await session.scalars(surviving_rec_stmt)).all():
        stitle, sbody, _ssnip = decrypt_record_fields(cipher, dek, srec)
        surviving_blob = f"{stitle} {sbody}"
        if srec.happened_on is not None:
            iso_d = srec.happened_on.isoformat()
            surviving_terms.add(iso_d)
            surviving_terms.update(iso_d.split("-"))
            surviving_blob = f"{surviving_blob} {iso_d}"
        for stok in (
            *tokenize_words_for_provenance_scrub(surviving_blob),
            *tokenize_for_ephemeral_search(surviving_blob),
        ):
            if len(stok.strip()) >= 2:
                surviving_terms.add(stok.strip().lower())

    surviving_fact_stmt = select(FactRow).where(
        FactRow.user_id == uid,
        FactRow.status != FactStatus.REJECTED.value,
        FactRow.invalid_at.is_(None),
    )
    if matched_fact_id_set:
        surviving_fact_stmt = surviving_fact_stmt.where(
            FactRow.id.not_in(list(matched_fact_id_set))
        )
    for sfrow in (await session.scalars(surviving_fact_stmt)).all():
        sf_txt = decrypt_fact_content(cipher, dek, sfrow)
        if sfrow.trigger_date is not None:
            t_iso = sfrow.trigger_date.isoformat()
            surviving_terms.add(t_iso)
            surviving_terms.update(t_iso.split("-"))
            sf_txt = f"{sf_txt} {t_iso}"
        for stok in (
            *tokenize_words_for_provenance_scrub(sf_txt),
            *tokenize_for_ephemeral_search(sf_txt),
        ):
            if len(stok.strip()) >= 2:
                surviving_terms.add(stok.strip().lower())

    exclusive_secret_terms = tuple(
        dt
        for dt in distinctive_terms
        if dt not in _GENERIC_SCRUB_STOP_TERMS and dt not in surviving_terms
    )
    explicit_topic_phrases = (clean_topic,) if len(clean_topic) >= 2 else ()
    # Keep `scrub_phrase_list` STRICTLY for multi-character whole phrases (never single tokens!)
    scrub_phrase_list = list(
        dict.fromkeys(
            p.strip()
            for p in (
                *forgotten_titles,
                *forgotten_fact_texts,
            )
            if _is_nontrivial_scrub_phrase(p)
        )
    )
    scrub_matcher = ForgetScrubMatcher.from_phrases(
        scrub_phrase_list,
        explicit_phrases=explicit_topic_phrases,
        exclusive_terms=exclusive_secret_terms,
    )

    # 2. Match ChatCitationRows & ChatMessageRows
    cited_msg_ids: set[UUID] = set()
    if matched_record_id_set:
        cit_msg_rows = (
            await session.scalars(
                select(ChatCitationRow.message_id).where(
                    ChatCitationRow.user_id == uid,
                    ChatCitationRow.record_id.in_(list(matched_record_id_set)),
                )
            )
        ).all()
        cited_msg_ids.update(cit_msg_rows)

    global_anchor_ids = set(
        (
            await session.scalars(
                select(PersonRow.id).where(
                    PersonRow.user_id == uid,
                    PersonRow.slug == UNASSIGNED_PERSON_SLUG,
                )
            )
        ).all()
    )

    msg_stmt = select(ChatMessageRow).where(ChatMessageRow.user_id == uid)
    if scoped_person_id is not None:
        candidate_pids = [scoped_person_id, *global_anchor_ids]
        msg_stmt = msg_stmt.where(ChatMessageRow.person_id.in_(candidate_pids))
    msg_stmt = msg_stmt.order_by(
        ChatMessageRow.thread_id.asc(),
        ChatMessageRow.created_at.asc(),
        ChatMessageRow.id.asc(),
    )
    all_candidate_msgs = list((await session.scalars(msg_stmt)).all())

    matched_msgs_by_id: dict[UUID, ChatMessageRow] = {}
    decrypted_msg_text: dict[UUID, str] = {}
    decrypted_msg_cards: dict[UUID, list[dict[str, object]]] = {}

    for mrow in all_candidate_msgs:
        m_text = cipher.decrypt_str(
            dek,
            mrow.content_enc,
            user_id=uid,
            table="chat_messages",
            column="content_enc",
            row_id=mrow.id,
        )
        extra_msg_parts: list[str] = []
        if mrow.whisper_enc is not None:
            w_txt = cipher.decrypt_str(
                dek,
                mrow.whisper_enc,
                user_id=uid,
                table="chat_messages",
                column="whisper_enc",
                row_id=mrow.id,
            ).strip()
            if w_txt:
                extra_msg_parts.append(w_txt)
        if mrow.perspectives_enc is not None:
            raw_persp = cipher.decrypt_json(
                dek,
                mrow.perspectives_enc,
                user_id=uid,
                table="chat_messages",
                column="perspectives_enc",
                row_id=mrow.id,
            )
            if isinstance(raw_persp, list):
                extra_msg_parts.extend(
                    val for p in raw_persp if (val := _extract_json_string_values(p))
                )
            elif raw_persp:
                val = _extract_json_string_values(raw_persp)
                if val:
                    extra_msg_parts.append(val)
        if mrow.suggestions_enc is not None:
            raw_sugg = cipher.decrypt_json(
                dek,
                mrow.suggestions_enc,
                user_id=uid,
                table="chat_messages",
                column="suggestions_enc",
                row_id=mrow.id,
            )
            if isinstance(raw_sugg, list):
                extra_msg_parts.extend(
                    val for s in raw_sugg if (val := _extract_json_string_values(s))
                )
            elif raw_sugg:
                val = _extract_json_string_values(raw_sugg)
                if val:
                    extra_msg_parts.append(val)
        if mrow.proposed_cards_enc is not None:
            raw_cards = cipher.decrypt_json(
                dek,
                mrow.proposed_cards_enc,
                user_id=uid,
                table="chat_messages",
                column="proposed_cards_enc",
                row_id=mrow.id,
            )
            if isinstance(raw_cards, list):
                dict_cards = [dict(c) for c in raw_cards if isinstance(c, Mapping)]
                decrypted_msg_cards[mrow.id] = dict_cards
                for cdict in dict_cards:
                    extra_msg_parts.append(
                        f"{cdict.get('title', '')} {cdict.get('previewBody', '')} {cdict.get('preview_body', '')}"
                    )

        combined_msg_and_cards = (
            f"{m_text}\n{' '.join(extra_msg_parts)}".strip() if extra_msg_parts else m_text
        )
        decrypted_msg_text[mrow.id] = m_text
        low_m = combined_msg_and_cards.lower()

        is_hit = False
        if mrow.id in cited_msg_ids:
            is_hit = True
        elif matched_record_id_set and any(
            rid in matched_record_id_set for rid in (mrow.referenced_record_ids or ())
        ):
            is_hit = True
        elif matched_id_strings and any(id_str in low_m for id_str in matched_id_strings):
            is_hit = True
        elif clean_topic and _matches_topic_query(
            clean_topic=clean_topic,
            topic_tokens=topic_tokens,
            text=combined_msg_and_cards,
            topic_date_spans=topic_date_spans,
            retriever=retriever,
        ):
            is_hit = True
        elif scrub_matcher.matches_text(combined_msg_and_cards):
            is_hit = True

        if is_hit:
            matched_msgs_by_id[mrow.id] = mrow
            _register_snippet(m_text)

    # Pair adjacent user <-> assistant turn messages when one half cited/echoed the forgotten target
    for idx, mrow in enumerate(all_candidate_msgs):
        if mrow.id not in matched_msgs_by_id:
            continue
        if mrow.role == ChatRole.ASSISTANT.value and idx > 0:
            prev_m = all_candidate_msgs[idx - 1]
            if prev_m.thread_id == mrow.thread_id and prev_m.role == ChatRole.USER.value:
                prev_txt = decrypted_msg_text.get(prev_m.id, "")
                if (
                    prev_m.id in matched_msgs_by_id
                    or scrub_matcher.matches_text(prev_txt)
                    or not (
                        mrow.referenced_record_ids
                        and set(mrow.referenced_record_ids) - matched_record_id_set
                    )
                ):
                    matched_msgs_by_id[prev_m.id] = prev_m
        elif mrow.role == ChatRole.USER.value and idx + 1 < len(all_candidate_msgs):
            next_m = all_candidate_msgs[idx + 1]
            if next_m.thread_id == mrow.thread_id and next_m.role == ChatRole.ASSISTANT.value:
                matched_msgs_by_id[next_m.id] = next_m

    affected_thread_ids: set[UUID] = {m.thread_id for m in matched_msgs_by_id.values()}

    # 3. Identify ChatThreadRows whose rolling_summary_enc must be reset to None
    thread_rows = list(
        (await session.scalars(select(ChatThreadRow).where(ChatThreadRow.user_id == uid))).all()
    )
    threads_to_reset: list[ChatThreadRow] = []
    for trow in thread_rows:
        if trow.rolling_summary_enc is None:
            continue
        should_reset = (
            trow.id in affected_thread_ids
            or trow.person_id in affected_person_ids
            or (
                trow.person_id in global_anchor_ids
                and bool(affected_person_ids or affected_thread_ids)
            )
        )
        if not should_reset and (clean_topic or not scrub_matcher.is_empty):
            dec_sum = cipher.decrypt_str(
                dek,
                trow.rolling_summary_enc,
                user_id=uid,
                table="chat_threads",
                column="rolling_summary_enc",
                row_id=trow.id,
            )
            if scrub_matcher.matches_text(dec_sum) or (
                clean_topic
                and _matches_topic_query(
                    clean_topic=clean_topic,
                    topic_tokens=topic_tokens,
                    text=dec_sum,
                    topic_date_spans=topic_date_spans,
                    retriever=retriever,
                )
            ):
                should_reset = True
        if should_reset:
            threads_to_reset.append(trow)

    # 4. Identify affected PersonRows & SocialCircleRows & ProactiveSparkRows
    for prow in person_rows:
        if prow.id in affected_person_ids:
            continue
        if scoped_person_id is not None and prow.id != scoped_person_id:
            continue
        existing_pp = decrypt_person_page(cipher, dek, prow)
        if existing_pp is None:
            continue
        if _person_page_references_forgotten(
            existing_pp,
            matched_record_id_set=matched_record_id_set,
            scrub_matcher=scrub_matcher,
        ):
            affected_person_ids.add(prow.id)

    circle_rows = list(
        (
            await session.scalars(
                select(SocialCircleRow).where(
                    SocialCircleRow.user_id == uid,
                    SocialCircleRow.deleted_at.is_(None),
                )
            )
        ).all()
    )
    circles_to_rebuild: list[SocialCircleRow] = []
    for crow in circle_rows:
        member_overlap = bool(set(crow.member_person_ids) & affected_person_ids)
        cpage = decrypt_circle_page(cipher, dek, crow)
        raw_cname = decrypt_circle_display_name(cipher, dek, crow)
        page_cites_target = _circle_page_references_forgotten(
            raw_cname,
            cpage,
            matched_record_id_set=matched_record_id_set,
            scrub_matcher=scrub_matcher,
        )
        if member_overlap or page_cites_target:
            circles_to_rebuild.append(crow)

    spark_rows = list(
        (
            await session.scalars(select(ProactiveSparkRow).where(ProactiveSparkRow.user_id == uid))
        ).all()
    )
    sparks_to_purge: list[ProactiveSparkRow] = []
    for srow in spark_rows:
        cites_rec = bool(set(srow.source_record_ids or ()) & matched_record_id_set)
        matches_text = False
        if not cites_rec and (clean_topic or not scrub_matcher.is_empty):
            if scoped_person_id is None or srow.person_id in (None, scoped_person_id):
                raw_sp = cipher.decrypt_json(
                    dek,
                    srow.payload_enc,
                    user_id=uid,
                    table="proactive_sparks",
                    column="payload_enc",
                    row_id=srow.id,
                )
                sp_text = (
                    f"{raw_sp.get('title', '')} {raw_sp.get('body', '')}"
                    if isinstance(raw_sp, Mapping)
                    else _extract_json_string_values(raw_sp)
                )
                matches_text = scrub_matcher.matches_text(sp_text) or bool(
                    clean_topic
                    and _matches_topic_query(
                        clean_topic=clean_topic,
                        topic_tokens=topic_tokens,
                        text=sp_text,
                        topic_date_spans=topic_date_spans,
                        retriever=retriever,
                    )
                )
        if cites_rec or matches_text:
            sparks_to_purge.append(srow)

    messages_to_exclude = [
        m
        for m in matched_msgs_by_id.values()
        if not delete_chat_messages and not m.excluded_from_context
    ]
    messages_to_delete = list(matched_msgs_by_id.values()) if delete_chat_messages else []

    if dry_run:
        return ForgetProvenanceStats(
            dry_run=True,
            scrubbed_record_count=len(matched_record_rows),
            scrubbed_fact_count=len(matched_fact_rows),
            excluded_chat_message_count=len(messages_to_exclude),
            deleted_chat_message_count=len(messages_to_delete),
            reset_thread_summary_count=len(threads_to_reset),
            rebuilt_person_page_count=len(affected_person_ids),
            rebuilt_circle_page_count=len(circles_to_rebuild),
            purged_spark_count=len(sparks_to_purge),
            matched_record_ids=tuple(matched_record_rows.keys()),
            matched_fact_ids=tuple(matched_fact_rows.keys()),
            matched_snippets=tuple(matched_snippets),
            affected_person_ids=tuple(sorted(affected_person_ids, key=str)),
        )

    # =========================================================================
    # Execute Atomic Multi-Target Cryptographic Forget Mutation
    # =========================================================================
    deleted_blob_keys: list[str] = []

    def _matches_forgotten_content(text: str) -> bool:
        if not text:
            return False
        if scrub_matcher.matches_text(text):
            return True
        return bool(
            clean_topic
            and _matches_topic_query(
                clean_topic=clean_topic,
                topic_tokens=topic_tokens,
                text=text,
                topic_date_spans=topic_date_spans,
                retriever=retriever,
            )
        )

    # Target 1: Tombstone + physically scrub RecordRows & FactRows + cancel reminders
    matched_capture_ids: set[UUID] = set()
    for rec in matched_record_rows.values():
        if rec.capture_id is not None:
            matched_capture_ids.add(rec.capture_id)
        if rec.deleted_at is None:
            rec.deleted_at = now
            rec.updated_at = now
            rec.version += 1
        if hard_scrub_ciphertexts:
            if rec.media_object_key:
                deleted_blob_keys.append(rec.media_object_key)
                rec.media_object_key = None
            rec.title_enc = cipher.encrypt_str(
                dek,
                "",
                user_id=uid,
                table="records",
                column="title_enc",
                row_id=rec.id,
            )
            rec.body_enc = cipher.encrypt_str(
                dek,
                "",
                user_id=uid,
                table="records",
                column="body_enc",
                row_id=rec.id,
            )
            rec.snippet_enc = None
            rec.card_meta_enc = None

    fact_ids_to_cancel: list[UUID] = []
    for frow in matched_fact_rows.values():
        fact_ids_to_cancel.append(frow.id)
        if frow.capture_id is not None:
            matched_capture_ids.add(frow.capture_id)
        if frow.status != FactStatus.REJECTED.value or frow.invalid_at is None:
            frow.status = FactStatus.REJECTED.value
            frow.invalid_at = now
            frow.updated_at = now
            frow.version += 1
        if hard_scrub_ciphertexts:
            frow.content_enc = cipher.encrypt_str(
                dek,
                "",
                user_id=uid,
                table="facts",
                column="content_enc",
                row_id=frow.id,
            )

    if fact_ids_to_cancel:
        await cancel_reminders_for_facts(
            session,
            user_id=uid,
            fact_ids=fact_ids_to_cancel,
            now=now,
        )

    scrubbed_capture_count = 0
    scrubbed_inbox_count = 0
    scrubbed_reminder_count = 0

    if hard_scrub_ciphertexts:
        # Target 1b: Scrub matching CaptureRows (`raw_text_enc`, transcripts, splits, audio/image blobs)
        cap_stmt = select(CaptureRow).where(CaptureRow.user_id == uid)
        if scoped_person_id is not None:
            cap_stmt = cap_stmt.where(
                or_(
                    CaptureRow.scoped_person_id == scoped_person_id,
                    CaptureRow.scoped_person_id.is_(None),
                    CaptureRow.id.in_(list(matched_capture_ids))
                    if matched_capture_ids
                    else CaptureRow.id.is_(None),
                )
            )
        candidate_captures = list((await session.scalars(cap_stmt)).all())
        scrubbed_capture_ids: set[UUID] = set()
        for cap in candidate_captures:
            cap_hit = cap.id in matched_capture_ids
            if not cap_hit and (clean_topic or not scrub_matcher.is_empty):
                cap_parts: list[str] = []
                for col_name, raw_val in (
                    ("raw_text_enc", cap.raw_text_enc),
                    ("transcript_enc", cap.transcript_enc),
                    ("transcript_marked_enc", cap.transcript_marked_enc),
                ):
                    if raw_val is not None:
                        cap_parts.append(
                            cipher.decrypt_str(
                                dek,
                                raw_val,
                                user_id=uid,
                                table="captures",
                                column=col_name,
                                row_id=cap.id,
                            )
                        )
                if cap.splits_summary_enc is not None:
                    splits_values = _extract_json_string_values(
                        cipher.decrypt_json(
                            dek,
                            cap.splits_summary_enc,
                            user_id=uid,
                            table="captures",
                            column="splits_summary_enc",
                            row_id=cap.id,
                        )
                    )
                    if splits_values:
                        cap_parts.append(splits_values)
                if _matches_forgotten_content(" ".join(cap_parts)):
                    cap_hit = True
            if not cap_hit:
                continue

            scrubbed_capture_ids.add(cap.id)
            surviving_on_cap = await session.scalar(
                select(RecordRow.id)
                .where(
                    RecordRow.user_id == uid,
                    RecordRow.capture_id == cap.id,
                    RecordRow.deleted_at.is_(None),
                    RecordRow.id.not_in(list(matched_record_id_set))
                    if matched_record_id_set
                    else RecordRow.id.is_not(None),
                )
                .limit(1)
            )
            if surviving_on_cap is None:
                if cap.audio_object_key:
                    deleted_blob_keys.append(cap.audio_object_key)
                    cap.audio_object_key = None
                if cap.image_object_key:
                    deleted_blob_keys.append(cap.image_object_key)
                    cap.image_object_key = None
                cap.raw_text_enc = None
                cap.transcript_enc = None
                cap.transcript_marked_enc = None
                cap.splits_summary_enc = None
            else:
                cap.raw_text_enc = None
                cap.transcript_enc = None
                cap.transcript_marked_enc = None
                if cap.splits_summary_enc is not None:
                    dec_splits = cipher.decrypt_json(
                        dek,
                        cap.splits_summary_enc,
                        user_id=uid,
                        table="captures",
                        column="splits_summary_enc",
                        row_id=cap.id,
                    )
                    if isinstance(dec_splits, dict) and isinstance(dec_splits.get("splits"), list):
                        kept_splits = [
                            s
                            for s in dec_splits["splits"]
                            if not (
                                isinstance(s, Mapping)
                                and (
                                    str(s.get("materialId") or "").lower() in matched_id_strings
                                    or _matches_forgotten_content(_extract_json_string_values(s))
                                )
                            )
                        ]
                        cap.splits_summary_enc = (
                            cipher.encrypt_json(
                                dek,
                                {**dec_splits, "splits": kept_splits},
                                user_id=uid,
                                table="captures",
                                column="splits_summary_enc",
                                row_id=cap.id,
                            )
                            if kept_splits
                            else None
                        )
                    else:
                        cap.splits_summary_enc = None
        scrubbed_capture_count = len(scrubbed_capture_ids)

        # Target 1c: Delete matching InboxItemRows (`payload_enc`, `record_id`, `capture_id`)
        inbox_stmt = select(InboxItemRow).where(InboxItemRow.user_id == uid)
        if scoped_person_id is not None:
            inbox_stmt = inbox_stmt.where(
                or_(
                    InboxItemRow.person_id == scoped_person_id,
                    InboxItemRow.person_id.is_(None),
                )
            )
        inbox_ids_to_delete: list[UUID] = []
        for irow in (await session.scalars(inbox_stmt)).all():
            inb_hit = (irow.record_id is not None and irow.record_id in matched_record_id_set) or (
                irow.capture_id is not None and irow.capture_id in scrubbed_capture_ids
            )
            if not inb_hit and (clean_topic or not scrub_matcher.is_empty):
                raw_payload = cipher.decrypt_json(
                    dek,
                    irow.payload_enc,
                    user_id=uid,
                    table="inbox_items",
                    column="payload_enc",
                    row_id=irow.id,
                )
                if _matches_forgotten_content(_extract_json_string_values(raw_payload)):
                    inb_hit = True
            if inb_hit:
                inbox_ids_to_delete.append(irow.id)
        if inbox_ids_to_delete:
            scrubbed_inbox_count = len(inbox_ids_to_delete)
            await session.execute(
                delete(InboxItemRow).where(
                    InboxItemRow.user_id == uid,
                    InboxItemRow.id.in_(inbox_ids_to_delete),
                )
            )

        # Target 1d: Scrub matching PersonRow.short_memo_enc, context_sub_enc, traits_enc
        target_profile_persons = (
            [person_by_id[scoped_person_id]]
            if scoped_person_id is not None and scoped_person_id in person_by_id
            else list(person_by_id.values())
        )
        for prow in target_profile_persons:
            profile_changed = False
            if prow.short_memo_enc is not None:
                dec_memo = cipher.decrypt_str(
                    dek,
                    prow.short_memo_enc,
                    user_id=uid,
                    table="persons",
                    column="short_memo_enc",
                    row_id=prow.id,
                )
                if _matches_forgotten_content(dec_memo):
                    prow.short_memo_enc = None
                    profile_changed = True
            if prow.context_sub_enc is not None:
                dec_sub = cipher.decrypt_str(
                    dek,
                    prow.context_sub_enc,
                    user_id=uid,
                    table="persons",
                    column="context_sub_enc",
                    row_id=prow.id,
                )
                if _matches_forgotten_content(dec_sub):
                    prow.context_sub_enc = None
                    profile_changed = True
            if prow.traits_enc is not None:
                raw_traits = cipher.decrypt_json(
                    dek,
                    prow.traits_enc,
                    user_id=uid,
                    table="persons",
                    column="traits_enc",
                    row_id=prow.id,
                )
                if isinstance(raw_traits, list):
                    kept_traits = [
                        t
                        for t in raw_traits
                        if not _matches_forgotten_content(_extract_json_string_values(t))
                    ]
                    if len(kept_traits) != len(raw_traits):
                        prow.traits_enc = (
                            cipher.encrypt_json(
                                dek,
                                kept_traits,
                                user_id=uid,
                                table="persons",
                                column="traits_enc",
                                row_id=prow.id,
                            )
                            if kept_traits
                            else None
                        )
                        profile_changed = True
            if profile_changed:
                affected_person_ids.add(prow.id)
                prow.version += 1
                prow.updated_at = now

        # Target 1e: Cancel & overwrite matching manual ReminderRows (`title_enc`)
        rem_stmt = select(ReminderRow).where(ReminderRow.user_id == uid)
        if scoped_person_id is not None:
            rem_stmt = rem_stmt.where(ReminderRow.person_id == scoped_person_id)
        for rem in (await session.scalars(rem_stmt)).all():
            rem_hit = rem.fact_id is not None and rem.fact_id in matched_fact_id_set
            if not rem_hit and (clean_topic or not scrub_matcher.is_empty):
                rem_title = cipher.decrypt_str(
                    dek,
                    rem.title_enc,
                    user_id=uid,
                    table="reminders",
                    column="title_enc",
                    row_id=rem.id,
                )
                if _matches_forgotten_content(rem_title):
                    rem_hit = True
            if rem_hit:
                scrubbed_reminder_count += 1
                rem.status = ReminderStatus.CANCELLED.value
                rem.next_fire_at = None
                rem.title_enc = cipher.encrypt_str(
                    dek,
                    "",
                    user_id=uid,
                    table="reminders",
                    column="title_enc",
                    row_id=rem.id,
                )
                rem.version += 1
                rem.updated_at = now

        # Target 1f: Expire active ExportJobRows ONLY when at least one target was actually scrubbed
        has_any_scrubbed_target = bool(
            matched_record_rows
            or matched_fact_rows
            or scrubbed_capture_count
            or scrubbed_inbox_count
            or scrubbed_reminder_count
            or matched_msgs_by_id
            or threads_to_reset
            or affected_person_ids
            or circles_to_rebuild
            or sparks_to_purge
        )
        if has_any_scrubbed_target:
            active_exports = list(
                (
                    await session.scalars(
                        select(ExportJobRow).where(
                            ExportJobRow.user_id == uid,
                            ExportJobRow.status != ExportStatus.EXPIRED.value,
                        )
                    )
                ).all()
            )
            for exp in active_exports:
                if exp.archive_object_key:
                    deleted_blob_keys.append(exp.archive_object_key)
                    exp.archive_object_key = None
                exp.download_token_hash = None
                exp.status = ExportStatus.EXPIRED.value

    # Target 2: Delete ChatCitationRows & exclude/delete matched ChatMessageRows
    if matched_record_id_set:
        await session.execute(
            delete(ChatCitationRow).where(
                ChatCitationRow.user_id == uid,
                ChatCitationRow.record_id.in_(list(matched_record_id_set)),
            )
        )

    deleted_count_by_thread: dict[UUID, int] = {}
    if delete_chat_messages and messages_to_delete:
        del_msg_ids = [m.id for m in messages_to_delete]
        for m in messages_to_delete:
            deleted_count_by_thread[m.thread_id] = deleted_count_by_thread.get(m.thread_id, 0) + 1
        await session.execute(
            delete(ChatCitationRow).where(
                ChatCitationRow.user_id == uid,
                ChatCitationRow.message_id.in_(del_msg_ids),
            )
        )
        await session.execute(
            delete(ChatMessageRow).where(
                ChatMessageRow.user_id == uid,
                ChatMessageRow.id.in_(del_msg_ids),
            )
        )
    else:
        for m in matched_msgs_by_id.values():
            m.excluded_from_context = True
            if matched_record_id_set and m.referenced_record_ids:
                m.referenced_record_ids = [
                    rid for rid in m.referenced_record_ids if rid not in matched_record_id_set
                ]
            if hard_scrub_ciphertexts:
                m.content_enc = cipher.encrypt_str(
                    dek,
                    "",
                    user_id=uid,
                    table="chat_messages",
                    column="content_enc",
                    row_id=m.id,
                )
                m.whisper_enc = None
                m.perspectives_enc = None
                m.suggestions_enc = None
            if m.proposed_cards_enc is not None:
                existing_cards = decrypted_msg_cards.get(m.id, [])
                kept_applied_cards = [
                    cdict
                    for cdict in existing_cards
                    if str(cdict.get("status") or "") == "applied"
                    and not scrub_matcher.matches_text(
                        f"{cdict.get('title', '')} {cdict.get('previewBody', '')} {cdict.get('preview_body', '')}"
                    )
                ]
                if kept_applied_cards:
                    m.proposed_cards_enc = cipher.encrypt_json(
                        dek,
                        kept_applied_cards,
                        user_id=uid,
                        table="chat_messages",
                        column="proposed_cards_enc",
                        row_id=m.id,
                    )
                else:
                    m.proposed_cards_enc = None

    # Target 3: Reset ChatThreadRow.rolling_summary_enc = None
    thread_by_id = {t.id: t for t in thread_rows}
    for tid, dec_cnt in deleted_count_by_thread.items():
        t_obj = thread_by_id.get(tid)
        if t_obj is not None:
            t_obj.message_count = max(0, t_obj.message_count - dec_cnt)
            t_obj.updated_at = now

    for trow in threads_to_reset:
        trow.rolling_summary_enc = None
        trow.updated_at = now

    # Target 5 (before page rebuild flush): Purge ProactiveSparkRows
    if sparks_to_purge:
        purge_ids = [s.id for s in sparks_to_purge]
        await session.execute(
            delete(ProactiveSparkRow).where(
                ProactiveSparkRow.user_id == uid,
                ProactiveSparkRow.id.in_(purge_ids),
            )
        )

    await session.flush()

    # Target 4: Synchronously rebuild affected PersonPages & CirclePages from surviving records
    rebuilt_person_count = 0
    force_fact_resynth = bool(matched_fact_rows)
    for pid in sorted(affected_person_ids, key=str):
        prow_target = person_by_id.get(pid)
        if prow_target is None:
            continue
        await rebuild_person_living_page_in_session(
            session,
            cipher=cipher,
            dek=dek,
            scope=scope,
            person_row=prow_target,
            now=now,
            bump_cursor=True,
            scrub_phrases=scrub_phrase_list,
            scrub_matcher=scrub_matcher,
            force_resynthesize_facts=force_fact_resynth,
        )
        rebuilt_person_count += 1

    rebuilt_circle_count = 0
    if circles_to_rebuild:
        corpus = await load_circle_corpus_snapshot_in_session(
            session,
            cipher=cipher,
            dek=dek,
            scope=scope,
        )
        for crow in circles_to_rebuild:
            await rebuild_circle_living_page_in_session(
                session,
                cipher=cipher,
                dek=dek,
                scope=scope,
                circle_row=crow,
                now=now,
                corpus=corpus,
                bump_cursor=True,
                scrub_phrases=scrub_phrase_list,
                scrub_matcher=scrub_matcher,
            )
            rebuilt_circle_count += 1

    await session.flush()

    from mindweave.modules.memory.infra.media_cache import invalidate_decrypted_media_cache

    for scrubbed_rid in matched_record_rows:
        invalidate_decrypted_media_cache(user_id=scope.user_id, material_id=scrubbed_rid)
    for scrubbed_bkey in dict.fromkeys(deleted_blob_keys):
        invalidate_decrypted_media_cache(user_id=scope.user_id, object_key=scrubbed_bkey)

    return ForgetProvenanceStats(
        dry_run=False,
        scrubbed_record_count=len(matched_record_rows),
        scrubbed_fact_count=len(matched_fact_rows),
        excluded_chat_message_count=len(messages_to_exclude),
        deleted_chat_message_count=len(messages_to_delete),
        reset_thread_summary_count=len(threads_to_reset),
        rebuilt_person_page_count=rebuilt_person_count,
        rebuilt_circle_page_count=rebuilt_circle_count,
        purged_spark_count=len(sparks_to_purge),
        matched_record_ids=tuple(matched_record_rows.keys()),
        matched_fact_ids=tuple(matched_fact_rows.keys()),
        matched_snippets=tuple(matched_snippets),
        deleted_blob_keys=tuple(dict.fromkeys(deleted_blob_keys)),
        scrubbed_capture_count=scrubbed_capture_count,
        scrubbed_inbox_count=scrubbed_inbox_count,
        scrubbed_reminder_count=scrubbed_reminder_count,
        affected_person_ids=tuple(sorted(affected_person_ids, key=str)),
    )
