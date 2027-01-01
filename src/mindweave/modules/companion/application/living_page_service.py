"""Application service for Living `PersonPage`s, `CirclePage`s, `ProactiveSpark`s & Action-Card `:apply`."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.clock import to_user_local
from mindweave.core.dependencies import AppContainer
from mindweave.core.dto import strip_forbidden_dev_jargon
from mindweave.core.errors import ConflictError, NotFoundError, ValidationFailedError
from mindweave.core.idempotency import hash_request_payload
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    ChatMessageRow,
    FactRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    SocialCircleRow,
    UserPreferenceRow,
)
from mindweave.modules.companion.application.dto import (
    ApplyActionCardRequest,
    CircleListResponse,
    CircleLivingPageDto,
    CreateCircleRequest,
    PatchCircleRequest,
    PatchPersonLivingPageRequest,
    PersonLivingPageDto,
    ProactiveSparkDto,
    ProposedActionCardDto,
    SharedMilestoneDto,
    SparkFeedbackRequest,
    SparkFeedbackResponse,
    SparkListResponse,
    TraitClaimItemDto,
)
from mindweave.modules.companion.domain.proactive_sparks import (
    SparkCandidate,
    _is_in_quiet_hours,
    adapt_interruption_bar,
    select_eligible_sparks,
)
from mindweave.modules.memory.domain.living_pages import (
    CirclePage,
    PersonPage,
    _is_pure_dietary_or_taboo_text,
    discover_candidate_circles,
    format_circle_page_markdown,
    format_person_page_markdown,
    synthesize_deterministic_circle_page,
)
from mindweave.modules.memory.domain.peer_representation import PeerCardValidationError
from mindweave.modules.memory.infra.forget_provenance import (
    CircleCorpusSnapshot,
    decrypt_circle_page,
    decrypt_person_page,
    encrypt_circle_display_name,
    encrypt_circle_page,
    encrypt_person_page,
    load_circle_corpus_snapshot_in_session,
    query_person_fact_revision_in_session,
    rebuild_circle_living_page_in_session,
    rebuild_person_living_page_in_session,
    synthesize_current_circle_page_in_ram,
    synthesize_current_person_page_in_session,
)
from mindweave.modules.memory.infra.repository import (
    decrypt_person_display_name,
    require_person_row,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    CreatedBy,
    FactStatus,
    FactType,
    PersonState,
    Polarity,
    RecordReviewState,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.scopes import UserScope

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_ROBOTIC_PERSON_ROLE_RE = re.compile(r"手[帐账]人物")
_GENERIC_CARD_TITLE_PREFIX_RE = re.compile(
    r"^(?:手[帐账]便签|历史素材|聊天随手备忘|随手备忘|日常备忘|记录)[：:]\s*"
)
_ARC_PAREN_EXAMPLE_RE = re.compile(r"（(如|最近)[：:]([^）]{1,160})）")
_ARC_TAIL_EXAMPLE_RE = re.compile(r"(最近包括)[：:]([^。！？\n]{1,160})(?=[。！？]|$)")
_SPARK_FEEDBACK_STATUS_MAP: dict[str, str] = {
    "engage": "engaged",
    "dismiss": "dismissed",
    "snooze": "snoozed",
}


def _clean_example_clause(inner: str) -> str:
    cleaned = _ROBOTIC_PERSON_ROLE_RE.sub("朋友", inner.strip())
    cleaned = _GENERIC_CARD_TITLE_PREFIX_RE.sub("", cleaned)
    if "：" in cleaned:
        head, tail = cleaned.split("：", 1)
        if 1 <= len(head.strip()) <= 20 and tail.strip():
            cleaned = tail.strip()
    cleaned = cleaned.rstrip("；;，, ")
    cleaned = re.sub(r"\s*[；;]+\s*", "，", cleaned)
    return cleaned.rstrip("；;，, ")


def _polish_consumer_prose(text: str) -> str:
    if not text:
        return text
    polished = _ROBOTIC_PERSON_ROLE_RE.sub("朋友", text)
    polished = _ARC_PAREN_EXAMPLE_RE.sub(
        lambda m: f"（{m.group(1)}：{_clean_example_clause(m.group(2))}）",
        polished,
    )
    polished = _ARC_TAIL_EXAMPLE_RE.sub(
        lambda m: f"{m.group(1)}：{_clean_example_clause(m.group(2))}",
        polished,
    )
    return polished


def _polish_milestone_summary(summary: str) -> str:
    cleaned = _ROBOTIC_PERSON_ROLE_RE.sub("朋友", summary.strip())
    cleaned = _GENERIC_CARD_TITLE_PREFIX_RE.sub("", cleaned)
    cleaned = cleaned.rstrip("；; ")
    return cleaned or summary.strip()


def polish_consumer_living_page(page: PersonPage) -> PersonPage:
    """Polish robotic `'手帐人物'` and `'如：标题：正文；'` artifacts into warm consumer `'朋友'` prose."""
    new_arc = _polish_consumer_prose(page.relationship_arc)
    new_gaps = tuple(_polish_consumer_prose(g) for g in page.epistemic_gaps)
    new_milestones = tuple(
        ms.model_copy(update={"summary": _polish_milestone_summary(ms.summary)})
        for ms in page.shared_milestones
    )
    if (
        new_arc == page.relationship_arc
        and new_gaps == page.epistemic_gaps
        and new_milestones == page.shared_milestones
    ):
        return page
    return page.model_copy(
        update={
            "relationship_arc": new_arc,
            "epistemic_gaps": new_gaps,
            "shared_milestones": new_milestones,
        }
    )


def polish_consumer_circle_page(page: CirclePage) -> CirclePage:
    """Polish robotic `'如：标题：正文；'` artifacts on `CirclePage` unless `circle_vibe` is user-locked."""
    locked = set(page.user_locked_fields)
    new_vibe = (
        page.circle_vibe if "circle_vibe" in locked else _polish_consumer_prose(page.circle_vibe)
    )
    new_eps = tuple(
        ep.model_copy(update={"summary": _polish_milestone_summary(ep.summary)})
        for ep in page.shared_episodes
    )
    if new_vibe == page.circle_vibe and new_eps == page.shared_episodes:
        return page
    return page.model_copy(update={"circle_vibe": new_vibe, "shared_episodes": new_eps})


def _normalize_circle_slug(raw_slug: str | None, *, fallback_id: UUID) -> str:
    if raw_slug and raw_slug.strip():
        cleaned = _SLUG_CLEAN_RE.sub("-", raw_slug.strip().lower()).strip("-")
        if cleaned:
            return cleaned[:64]
    return f"circle-{fallback_id.hex[-12:]}"


def _person_page_to_dto(
    *,
    person_row: PersonRow,
    person_name: str,
    page: PersonPage,
) -> PersonLivingPageDto:
    polished = polish_consumer_living_page(page)
    return PersonLivingPageDto(
        person_id=person_row.id,
        person_name=person_name,
        tier=Tier.from_any(person_row.tier),
        relationship_arc=polished.relationship_arc,
        shared_milestones=[
            SharedMilestoneDto(
                record_id=ms.record_id,
                happened_on=ms.happened_on,
                summary=ms.summary,
            )
            for ms in polished.shared_milestones
        ],
        practical_notes=list(polished.practical_notes),
        epistemic_gaps=list(polished.epistemic_gaps),
        user_pinned_overrides=list(polished.user_pinned_overrides),
        peer_card=(
            polished.peer_card.model_dump(mode="json") if polished.peer_card is not None else None
        ),
        markdown=format_person_page_markdown(polished, include_practical_notes=False),
        source_cursor_seq=polished.source_cursor_seq,
        version=person_row.version,
        updated_at=polished.updated_at,
    )


def _circle_page_to_dto(
    *,
    circle_row: SocialCircleRow,
    page: CirclePage,
    member_names: Mapping[str, str],
) -> CircleLivingPageDto:
    polished = polish_consumer_circle_page(page)
    member_uuids: list[UUID] = []
    for pid_str in polished.member_person_ids:
        try:
            member_uuids.append(UUID(pid_str))
        except ValueError:
            continue
    return CircleLivingPageDto(
        circle_id=circle_row.id,
        slug=circle_row.slug,
        display_name=polished.display_name,
        member_person_ids=member_uuids,
        circle_vibe=polished.circle_vibe,
        group_dynamics=[
            TraitClaimItemDto(
                claim=item.claim,
                evidence_record_ids=list(item.evidence_record_ids),
                confidence=item.confidence,
            )
            for item in polished.group_dynamics
        ],
        shared_episodes=[
            SharedMilestoneDto(
                record_id=ep.record_id,
                happened_on=ep.happened_on,
                summary=ep.summary,
            )
            for ep in polished.shared_episodes
        ],
        user_locked_fields=list(polished.user_locked_fields),
        markdown=format_circle_page_markdown(polished, member_names=member_names),
        source_cursor_seq=polished.source_cursor_seq,
        version=circle_row.version,
        updated_at=polished.updated_at,
    )


class LivingPageService:
    """Manages encrypted `PersonPage`s, `CirclePage`s, `ProactiveSpark`s, and Action-Card confirmation."""

    def __init__(self, container: AppContainer) -> None:
        self._container = container

    # -------------------------------------------------------------------------
    # Person Living Page (`GET/PATCH /persons/{person_id}/living-page`)
    # -------------------------------------------------------------------------

    async def get_person_living_page(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
    ) -> PersonLivingPageDto:
        async with self._container.db.user_session(scope) as session:
            person_row = await require_person_row(session, scope, person_id)
            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            person_name = (
                decrypt_person_display_name(self._container.cipher, dek, person_row).strip()
                or "朋友"
            )

            existing = decrypt_person_page(self._container.cipher, dek, person_row)
            _cand, _cnt, is_stale = await synthesize_current_person_page_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
                person_row=person_row,
                now=now,
                existing_page=existing,
            )

            if existing is None or is_stale:
                page, _rebuilt_cnt = await rebuild_person_living_page_in_session(
                    session,
                    cipher=self._container.cipher,
                    dek=dek,
                    scope=scope,
                    person_row=person_row,
                    now=now,
                )
            else:
                page = existing

            return _person_page_to_dto(
                person_row=person_row,
                person_name=person_name,
                page=page,
            )

    async def patch_person_living_page(
        self,
        *,
        scope: UserScope,
        person_id: UUID,
        req: PatchPersonLivingPageRequest,
        idem_key: str,
        route_path: str,
    ) -> PersonLivingPageDto:
        req_hash = hash_request_payload(
            {
                "personId": str(person_id),
                "patch": req.model_dump(mode="json", by_alias=True, exclude_unset=True),
            }
        )
        async with self._container.db.user_session(scope) as session:
            idem_row, hit = await self._container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="PATCH",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return PersonLivingPageDto.model_validate(hit.response_body)

            person_row = await require_person_row(session, scope, person_id)
            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            person_name = (
                decrypt_person_display_name(self._container.cipher, dek, person_row).strip()
                or "朋友"
            )

            base_page = decrypt_person_page(self._container.cipher, dek, person_row)
            if base_page is None:
                base_page, _cnt = await rebuild_person_living_page_in_session(
                    session,
                    cipher=self._container.cipher,
                    dek=dek,
                    scope=scope,
                    person_row=person_row,
                    now=now,
                )

            updates: dict[str, Any] = {"updated_at": now}
            if req.user_pinned_overrides is not None:
                updates["user_pinned_overrides"] = tuple(
                    dict.fromkeys(
                        strip_forbidden_dev_jargon(line.strip())
                        for line in req.user_pinned_overrides
                        if strip_forbidden_dev_jargon(line.strip())
                    )
                )
            if req.relationship_arc is not None:
                updates["relationship_arc"] = strip_forbidden_dev_jargon(
                    req.relationship_arc.strip()
                )
            if req.practical_notes is not None:
                updates["practical_notes"] = tuple(
                    dict.fromkeys(
                        strip_forbidden_dev_jargon(item.strip())
                        for item in req.practical_notes
                        if strip_forbidden_dev_jargon(item.strip())
                    )
                )
            if req.epistemic_gaps is not None:
                updates["epistemic_gaps"] = tuple(
                    dict.fromkeys(
                        strip_forbidden_dev_jargon(item.strip())
                        for item in req.epistemic_gaps
                        if strip_forbidden_dev_jargon(item.strip())
                    )
                )

            try:
                updated_page = PersonPage.model_validate({**base_page.model_dump(), **updates})
            except (PeerCardValidationError, ValidationError) as exc:
                raise ValidationFailedError(str(exc)) from exc

            _latest_f_ts, current_fact_rev_sig = await query_person_fact_revision_in_session(
                session,
                scope=scope,
                person_id=person_row.id,
            )
            person_row.person_page_enc = encrypt_person_page(
                self._container.cipher,
                dek,
                user_id=scope.user_id,
                person_id=person_row.id,
                page=updated_page,
                fact_rev_sig=current_fact_rev_sig,
            )
            person_row.version += 1
            person_row.updated_at = now
            await session.flush()

            dto = _person_page_to_dto(
                person_row=person_row,
                person_name=person_name,
                page=updated_page,
            )
            assert idem_row is not None
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto

    # -------------------------------------------------------------------------
    # Friend Circles (`GET/POST /circles`, `GET/PATCH /circles/{circle_id}`)
    # -------------------------------------------------------------------------

    async def _require_active_circle(
        self,
        session: AsyncSession,
        scope: UserScope,
        circle_id: UUID,
        *,
        for_update: bool = False,
    ) -> SocialCircleRow:
        stmt = select(SocialCircleRow).where(
            SocialCircleRow.id == circle_id,
            SocialCircleRow.user_id == scope.user_id,
            SocialCircleRow.deleted_at.is_(None),
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = await session.scalar(stmt)
        if row is None:
            raise NotFoundError("Friend circle not found")
        return row

    async def _ensure_circle_page_fresh(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        circle_row: SocialCircleRow,
        corpus: CircleCorpusSnapshot,
    ) -> CirclePage:
        now = self._container.clock.now()
        existing = decrypt_circle_page(self._container.cipher, dek, circle_row)
        _cand, is_stale = synthesize_current_circle_page_in_ram(
            cipher=self._container.cipher,
            dek=dek,
            circle_row=circle_row,
            existing_page=existing,
            corpus=corpus,
            now=now,
        )
        if existing is None or is_stale:
            return await rebuild_circle_living_page_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
                circle_row=circle_row,
                now=now,
                corpus=corpus,
            )
        return existing

    async def list_circles(
        self,
        *,
        scope: UserScope,
        discover: bool = False,
    ) -> CircleListResponse:
        async with self._container.db.user_session(scope) as session:
            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            corpus = await load_circle_corpus_snapshot_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
            )

            circle_rows = list(
                (
                    await session.scalars(
                        select(SocialCircleRow)
                        .where(
                            SocialCircleRow.user_id == scope.user_id,
                            SocialCircleRow.deleted_at.is_(None),
                        )
                        .order_by(SocialCircleRow.created_at.asc(), SocialCircleRow.slug.asc())
                    )
                ).all()
            )

            if discover and corpus.shared_episodes:
                existing_member_sets = {
                    frozenset(str(pid) for pid in crow.member_person_ids) for crow in circle_rows
                }
                existing_slugs = {
                    s
                    for s in (
                        await session.scalars(
                            select(SocialCircleRow.slug).where(
                                SocialCircleRow.user_id == scope.user_id
                            )
                        )
                    ).all()
                }
                discovered = discover_candidate_circles(
                    [(str(ep.record_id), set(parts)) for ep, parts in corpus.shared_episodes],
                    member_tiers=corpus.member_tiers,
                )
                for member_tuple in discovered:
                    m_set = frozenset(member_tuple)
                    if m_set in existing_member_sets:
                        continue
                    cid = new_id()
                    slug = _normalize_circle_slug(None, fallback_id=cid)
                    while slug in existing_slugs:
                        slug = f"circle-{secrets.token_hex(6)}"
                    existing_slugs.add(slug)
                    names = [corpus.member_names.get(pid, "好友") for pid in member_tuple[:3]]
                    auto_name = f"{'、'.join(names)}的小圈子"
                    new_crow = SocialCircleRow(
                        id=cid,
                        user_id=scope.user_id,
                        slug=slug,
                        display_name_enc=encrypt_circle_display_name(
                            self._container.cipher,
                            dek,
                            user_id=scope.user_id,
                            circle_id=cid,
                            display_name=auto_name,
                        ),
                        member_person_ids=[UUID(pid) for pid in member_tuple],
                        source_cursor_seq=0,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(new_crow)
                    await session.flush()
                    await rebuild_circle_living_page_in_session(
                        session,
                        cipher=self._container.cipher,
                        dek=dek,
                        scope=scope,
                        circle_row=new_crow,
                        now=now,
                        corpus=corpus,
                    )
                    circle_rows.append(new_crow)
                    existing_member_sets.add(m_set)

            dtos: list[CircleLivingPageDto] = []
            for crow in circle_rows:
                cpage = await self._ensure_circle_page_fresh(
                    session,
                    scope=scope,
                    dek=dek,
                    circle_row=crow,
                    corpus=corpus,
                )
                dtos.append(
                    _circle_page_to_dto(
                        circle_row=crow,
                        page=cpage,
                        member_names=corpus.member_names,
                    )
                )
            return CircleListResponse(items=dtos)

    async def create_circle(
        self,
        *,
        scope: UserScope,
        req: CreateCircleRequest,
        idem_key: str,
        route_path: str,
    ) -> tuple[CircleLivingPageDto, int]:
        req_hash = hash_request_payload(req.model_dump(mode="json", by_alias=True))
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
                return CircleLivingPageDto.model_validate(hit.response_body), hit.status_code

            dedup_members = list(dict.fromkeys(req.member_person_ids))
            for pid in dedup_members:
                prow = await require_person_row(session, scope, pid)
                if Tier.from_any(prow.tier) is Tier.SILVER:
                    raise ValidationFailedError(
                        "Silver Shield contacts cannot be added to shared friend circles.",
                        error_code="silver_member_not_allowed_in_circle",
                    )

            cid = new_id()
            explicit_ascii_slug = (
                _SLUG_CLEAN_RE.sub("-", req.slug.strip().lower()).strip("-")
                if req.slug and req.slug.strip()
                else ""
            )
            slug = _normalize_circle_slug(req.slug, fallback_id=cid)
            for _attempt in range(8):
                existing_slug_row = await session.scalar(
                    select(SocialCircleRow).where(
                        SocialCircleRow.user_id == scope.user_id,
                        SocialCircleRow.slug == slug,
                    )
                )
                if existing_slug_row is None:
                    break
                if explicit_ascii_slug:
                    if existing_slug_row.deleted_at is None:
                        raise ConflictError(
                            f"A friend circle with slug '{slug}' already exists.",
                            error_code="circle_slug_conflict",
                        )
                    slug = f"{explicit_ascii_slug[:51]}-{secrets.token_hex(6)}"
                else:
                    slug = f"circle-{secrets.token_hex(6)}"
            else:
                raise ConflictError(
                    f"A friend circle with slug '{slug}' already exists.",
                    error_code="circle_slug_conflict",
                )

            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            clean_name = strip_forbidden_dev_jargon(req.display_name.strip())
            if not clean_name:
                raise ValidationFailedError("displayName cannot be empty.")

            corpus = await load_circle_corpus_snapshot_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
            )

            seed_existing: CirclePage | None = None
            if req.circle_vibe is not None:
                clean_vibe = strip_forbidden_dev_jargon(req.circle_vibe.strip())
                try:
                    seed_existing = CirclePage(
                        circle_id=str(cid),
                        slug=slug,
                        display_name=clean_name,
                        member_person_ids=tuple(str(m) for m in dedup_members),
                        circle_vibe=clean_vibe,
                        user_locked_fields=("circle_vibe",),
                        source_cursor_seq=1,
                        updated_at=now,
                    )
                except (PeerCardValidationError, ValidationError) as exc:
                    raise ValidationFailedError(str(exc)) from exc

            try:
                cpage = synthesize_deterministic_circle_page(
                    circle_id=str(cid),
                    slug=slug,
                    display_name=clean_name,
                    member_person_ids=[str(m) for m in dedup_members],
                    member_tiers=corpus.member_tiers,
                    shared_episodes=corpus.shared_episodes,
                    existing_page=seed_existing,
                    latest_cursor_seq=1,
                    now=now,
                )
            except (PeerCardValidationError, ValidationError) as exc:
                raise ValidationFailedError(str(exc)) from exc

            crow = SocialCircleRow(
                id=cid,
                user_id=scope.user_id,
                slug=slug,
                display_name_enc=encrypt_circle_display_name(
                    self._container.cipher,
                    dek,
                    user_id=scope.user_id,
                    circle_id=cid,
                    display_name=cpage.display_name,
                ),
                member_person_ids=dedup_members,
                circle_page_enc=encrypt_circle_page(
                    self._container.cipher,
                    dek,
                    user_id=scope.user_id,
                    circle_id=cid,
                    page=cpage,
                ),
                source_cursor_seq=cpage.source_cursor_seq,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(crow)
            await session.flush()

            dto = _circle_page_to_dto(
                circle_row=crow,
                page=cpage,
                member_names=corpus.member_names,
            )
            assert idem_row is not None
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=201,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto, 201

    async def get_circle(
        self,
        *,
        scope: UserScope,
        circle_id: UUID,
    ) -> CircleLivingPageDto:
        async with self._container.db.user_session(scope) as session:
            crow = await self._require_active_circle(session, scope, circle_id)
            dek = await self._container.load_user_dek(session, scope)
            corpus = await load_circle_corpus_snapshot_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
            )
            cpage = await self._ensure_circle_page_fresh(
                session,
                scope=scope,
                dek=dek,
                circle_row=crow,
                corpus=corpus,
            )
            return _circle_page_to_dto(
                circle_row=crow,
                page=cpage,
                member_names=corpus.member_names,
            )

    async def patch_circle(
        self,
        *,
        scope: UserScope,
        circle_id: UUID,
        req: PatchCircleRequest,
        idem_key: str,
        route_path: str,
    ) -> CircleLivingPageDto:
        req_hash = hash_request_payload(
            {
                "circleId": str(circle_id),
                "patch": req.model_dump(mode="json", by_alias=True, exclude_unset=True),
            }
        )
        async with self._container.db.user_session(scope) as session:
            idem_row, hit = await self._container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="PATCH",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return CircleLivingPageDto.model_validate(hit.response_body)

            crow = await self._require_active_circle(
                session,
                scope,
                circle_id,
                for_update=True,
            )
            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            corpus = await load_circle_corpus_snapshot_in_session(
                session,
                cipher=self._container.cipher,
                dek=dek,
                scope=scope,
            )

            existing = await self._ensure_circle_page_fresh(
                session,
                scope=scope,
                dek=dek,
                circle_row=crow,
                corpus=corpus,
            )

            locked_list = (
                list(req.user_locked_fields)
                if req.user_locked_fields is not None
                else list(existing.user_locked_fields)
            )
            new_display_name = existing.display_name
            if req.display_name is not None:
                new_display_name = strip_forbidden_dev_jargon(req.display_name.strip())
                if "display_name" not in locked_list:
                    locked_list.append("display_name")

            new_vibe = existing.circle_vibe
            if req.circle_vibe is not None:
                new_vibe = strip_forbidden_dev_jargon(req.circle_vibe.strip())
                if "circle_vibe" not in locked_list:
                    locked_list.append("circle_vibe")

            if req.member_person_ids is not None:
                dedup_members = list(dict.fromkeys(req.member_person_ids))
                for pid in dedup_members:
                    prow = await require_person_row(session, scope, pid)
                    if Tier.from_any(prow.tier) is Tier.SILVER:
                        raise ValidationFailedError(
                            "Silver Shield contacts cannot be added to shared friend circles.",
                            error_code="silver_member_not_allowed_in_circle",
                        )
                crow.member_person_ids = dedup_members
            else:
                dedup_members = list(crow.member_person_ids)

            next_cursor = max(1, crow.source_cursor_seq + 1)
            try:
                patched_seed = existing.model_copy(
                    update={
                        "display_name": new_display_name,
                        "circle_vibe": new_vibe,
                        "member_person_ids": tuple(str(m) for m in dedup_members),
                        "user_locked_fields": tuple(dict.fromkeys(locked_list)),
                        "source_cursor_seq": next_cursor,
                        "updated_at": now,
                    }
                )
                # Validate explicitly before synthesis
                CirclePage.model_validate(patched_seed.model_dump())
                rebuilt = synthesize_deterministic_circle_page(
                    circle_id=str(crow.id),
                    slug=crow.slug,
                    display_name=new_display_name,
                    member_person_ids=[str(m) for m in dedup_members],
                    member_tiers=corpus.member_tiers,
                    shared_episodes=corpus.shared_episodes,
                    existing_page=patched_seed,
                    latest_cursor_seq=next_cursor,
                    now=now,
                )
            except (PeerCardValidationError, ValidationError) as exc:
                raise ValidationFailedError(str(exc)) from exc

            crow.display_name_enc = encrypt_circle_display_name(
                self._container.cipher,
                dek,
                user_id=scope.user_id,
                circle_id=crow.id,
                display_name=rebuilt.display_name,
            )
            crow.circle_page_enc = encrypt_circle_page(
                self._container.cipher,
                dek,
                user_id=scope.user_id,
                circle_id=crow.id,
                page=rebuilt,
            )
            crow.source_cursor_seq = rebuilt.source_cursor_seq
            crow.version += 1
            crow.updated_at = now
            await session.flush()

            dto = _circle_page_to_dto(
                circle_row=crow,
                page=rebuilt,
                member_names=corpus.member_names,
            )
            assert idem_row is not None
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=dto.model_dump(mode="json", by_alias=True),
            )
            return dto

    # -------------------------------------------------------------------------
    # Proactive Sparks (`GET /companion/sparks`, `POST /companion/sparks/{id}/feedback`)
    # -------------------------------------------------------------------------

    async def _evaluate_and_persist_sparks_in_session(
        self,
        session: AsyncSession,
        *,
        scope: UserScope,
        dek: bytes,
        pref_row: UserPreferenceRow | None,
        now: datetime,
    ) -> None:
        """Idempotently synthesize & DEK-encrypt eligible `ProactiveSparkRow`s (`<= 2/day`, `0` Silver)."""
        user_bar = float(pref_row.proactive_interruption_bar) if pref_row is not None else 0.55
        tz_name = (
            pref_row.timezone
            if (pref_row is not None and pref_row.timezone)
            else getattr(self._container.settings, "default_timezone", "Asia/Shanghai")
        )
        local_now = to_user_local(now, tz_name)
        local_today = local_now.date()

        if _is_in_quiet_hours(
            local_now.hour,
            local_minute=local_now.minute,
            quiet_start_hour=22,
            quiet_start_minute=30,
            quiet_end_hour=8,
            quiet_end_minute=30,
        ):
            return

        existing_rows = list(
            (
                await session.scalars(
                    select(ProactiveSparkRow).where(ProactiveSparkRow.user_id == scope.user_id)
                )
            ).all()
        )
        existing_sparks_today = sum(
            1 for sp in existing_rows if to_user_local(sp.created_at, tz_name).date() == local_today
        )
        if existing_sparks_today >= 2:
            return

        persisted_statuses = frozenset(
            {"open", "pending", "shown", "engaged", "dismissed", "snoozed"}
        )
        active_target_statuses = frozenset({"open", "pending", "shown", "snoozed"})
        seen_kind_record_keys: set[tuple[str, str]] = set()
        seen_active_target_keys: set[tuple[str, str | None, str | None]] = set()
        for sp in existing_rows:
            if sp.status in persisted_statuses:
                for srid in sp.source_record_ids or ():
                    seen_kind_record_keys.add((sp.kind, str(srid)))
            if sp.status in active_target_statuses:
                seen_active_target_keys.add(
                    (
                        sp.kind,
                        str(sp.person_id) if sp.person_id is not None else None,
                        str(sp.circle_id) if sp.circle_id is not None else None,
                    )
                )

        all_person_rows = list(
            (
                await session.scalars(
                    select(PersonRow).where(
                        PersonRow.user_id == scope.user_id,
                        PersonRow.deleted_at.is_(None),
                        PersonRow.archived_at.is_(None),
                        PersonRow.state != PersonState.ARCHIVED.value,
                        PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                    )
                )
            ).all()
        )
        non_silver_persons: dict[UUID, tuple[str, Tier]] = {}
        silver_pids: set[UUID] = set()
        for prow in all_person_rows:
            ptier = Tier.from_any(prow.tier)
            if ptier is Tier.SILVER:
                silver_pids.add(prow.id)
                continue
            pname = decrypt_person_display_name(self._container.cipher, dek, prow)
            non_silver_persons[prow.id] = (pname, ptier)

        if not non_silver_persons:
            return

        non_silver_pid_list = list(non_silver_persons.keys())
        rec_rows = list(
            (
                await session.scalars(
                    select(RecordRow)
                    .where(
                        RecordRow.user_id == scope.user_id,
                        RecordRow.person_id.in_(non_silver_pid_list),
                        RecordRow.deleted_at.is_(None),
                        RecordRow.review_state != RecordReviewState.HELD.value,
                    )
                    .order_by(
                        RecordRow.happened_on.desc().nulls_last(),
                        RecordRow.created_at.desc(),
                        RecordRow.id.desc(),
                    )
                )
            ).all()
        )
        if not rec_rows:
            return

        active_rec_by_id: dict[UUID, RecordRow] = {r.id: r for r in rec_rows}
        decrypted_rec_meta: dict[UUID, tuple[date, str, str, bool]] = {}
        latest_date_by_person: dict[UUID, date] = {}
        records_by_person: dict[UUID, list[RecordRow]] = {}

        for rec in rec_rows:
            eff_date = (
                rec.happened_on
                if rec.happened_on is not None
                else to_user_local(rec.created_at, tz_name).date()
            )
            prev_latest = latest_date_by_person.get(rec.person_id)
            if prev_latest is None or eff_date > prev_latest:
                latest_date_by_person[rec.person_id] = eff_date
            records_by_person.setdefault(rec.person_id, []).append(rec)

            raw_title = self._container.cipher.decrypt_str(
                dek,
                rec.title_enc,
                user_id=rec.user_id,
                table="records",
                column="title_enc",
                row_id=rec.id,
            ).strip()
            raw_body = self._container.cipher.decrypt_str(
                dek,
                rec.body_enc,
                user_id=rec.user_id,
                table="records",
                column="body_enc",
                row_id=rec.id,
            ).strip()
            is_dietary = _is_pure_dietary_or_taboo_text(f"{raw_title} {raw_body}".strip())
            decrypted_rec_meta[rec.id] = (eff_date, raw_title, raw_body, is_dietary)

        candidates: list[SparkCandidate] = []
        used_source_record_strs: set[str] = set()

        # 1. story_followup: 3-14 day old non-Silver life story record without newer follow-ups
        for pid, p_recs in records_by_person.items():
            pname, ptier = non_silver_persons[pid]
            pid_str = str(pid)
            if ("story_followup", pid_str, None) in seen_active_target_keys:
                continue
            person_latest = latest_date_by_person[pid]
            age_days = (local_today - person_latest).days
            if not (3 <= age_days <= 14):
                continue
            latest_recs = [r for r in p_recs if decrypted_rec_meta[r.id][0] == person_latest]
            chosen_rec: RecordRow | None = None
            for cand_rec in latest_recs:
                _, _, _, is_diet = decrypted_rec_meta[cand_rec.id]
                if (
                    not is_diet
                    and ("story_followup", str(cand_rec.id)) not in seen_kind_record_keys
                ):
                    chosen_rec = cand_rec
                    break
            if chosen_rec is None:
                continue

            _, r_title, r_body, is_diet = decrypted_rec_meta[chosen_rec.id]

            def _clean_trunc(raw_val: str, limit: int) -> str:
                s = " ".join(raw_val.split()).strip()
                if len(s) <= limit:
                    return s
                head = s[:limit]
                for sep in ("。", "！", "？", "；", "，", "、", " "):
                    pos = head.rfind(sep)
                    if pos >= max(8, limit // 2):
                        return head[:pos].rstrip("，、：:；; ") + "…"
                return head.rstrip("，、：:；; ") + "…"

            raw_topic = (
                strip_forbidden_dev_jargon((r_title or r_body).strip()) or "前阵子聊到的近况"
            )
            clean_topic = _clean_trunc(raw_topic, 24)
            raw_excerpt = strip_forbidden_dev_jargon((r_body or r_title).strip())
            clean_excerpt = _clean_trunc(raw_excerpt, 56)
            rel_gain = 0.92 if ptier is Tier.GOLD else (0.82 if ptier is Tier.CRYSTAL else 0.78)
            rec_id_str = str(chosen_rec.id)
            if ptier is Tier.CRYSTAL:
                spark_title = f"{pname}相关备忘：{clean_topic}"
                spark_body = (
                    f"{age_days}天前记过和{pname}有关的事项「{clean_excerpt}」，"
                    "后续如需跟进可按记录节奏自然确认。"
                )
            else:
                spark_title = f"顺口问问{pname}：{clean_topic}"
                spark_body = (
                    f"{age_days}天前记过{pname}「{clean_excerpt}」，刚好可以顺口关心一下后续进展。"
                )
            candidates.append(
                SparkCandidate(
                    kind="story_followup",
                    person_id=pid_str,
                    circle_id=None,
                    tier=ptier,
                    is_pure_dietary_or_taboo_memo=is_diet,
                    relationship_gain=rel_gain,
                    story_continuity=0.88,
                    interruption_cost=0.12,
                    title=spark_title,
                    body=spark_body,
                    source_record_ids=(rec_id_str,),
                )
            )
            used_source_record_strs.add(rec_id_str)

        # 2. circle_reunion: non-Silver circles whose latest shared episode is >= 30 days old
        circle_rows = list(
            (
                await session.scalars(
                    select(SocialCircleRow).where(
                        SocialCircleRow.user_id == scope.user_id,
                        SocialCircleRow.deleted_at.is_(None),
                    )
                )
            ).all()
        )
        for crow in circle_rows:
            cid_str = str(crow.id)
            if ("circle_reunion", None, cid_str) in seen_active_target_keys:
                continue
            raw_members = list(crow.member_person_ids or ())
            if any(mpid in silver_pids for mpid in raw_members):
                continue
            valid_members = [mpid for mpid in raw_members if mpid in non_silver_persons]
            if len(valid_members) < 2:
                continue

            c_name = self._container.cipher.decrypt_str(
                dek,
                crow.display_name_enc,
                user_id=crow.user_id,
                table="social_circles",
                column="display_name_enc",
                row_id=crow.id,
            ).strip()
            cpage = decrypt_circle_page(self._container.cipher, dek, crow)
            latest_ep_date: date | None = None
            latest_ep_rid: str | None = None
            if cpage is not None and cpage.shared_episodes:
                for ep in cpage.shared_episodes:
                    raw_erid = ep.record_id[4:] if ep.record_id.startswith("rec_") else ep.record_id
                    try:
                        ep_uuid = UUID(raw_erid)
                    except ValueError:
                        continue
                    if ep_uuid not in active_rec_by_id:
                        continue
                    ep_date = decrypted_rec_meta[ep_uuid][0]
                    if latest_ep_date is None or ep_date > latest_ep_date:
                        latest_ep_date = ep_date
                        latest_ep_rid = str(ep_uuid)

            if (
                latest_ep_date is not None
                and latest_ep_rid is not None
                and (local_today - latest_ep_date).days >= 30
                and ("circle_reunion", latest_ep_rid) not in seen_kind_record_keys
                and latest_ep_rid not in used_source_record_strs
            ):
                days_since = (local_today - latest_ep_date).days
                member_labels = "、".join(non_silver_persons[m][0] for m in valid_members[:3])
                candidates.append(
                    SparkCandidate(
                        kind="circle_reunion",
                        person_id=None,
                        circle_id=cid_str,
                        tier=Tier.GOLD,
                        is_pure_dietary_or_taboo_memo=False,
                        relationship_gain=0.86,
                        story_continuity=0.84,
                        interruption_cost=0.12,
                        title=f"好久没聚：{c_name or member_labels}",
                        body=(
                            f"距离上次和{c_name or member_labels}一起活动已经过去{days_since}天了，"
                            "看看要不要找个周末顺手约个小局。"
                        ),
                        source_record_ids=(latest_ep_rid,),
                    )
                )
                used_source_record_strs.add(latest_ep_rid)

        # 3. warm_milestone: upcoming confirmed milestone facts within 0..7 days
        fact_rows = list(
            (
                await session.scalars(
                    select(FactRow).where(
                        FactRow.user_id == scope.user_id,
                        FactRow.person_id.in_(non_silver_pid_list),
                        FactRow.record_id.in_(list(active_rec_by_id.keys())),
                        FactRow.status == FactStatus.CONFIRMED.value,
                        FactRow.invalid_at.is_(None),
                        FactRow.superseded_by_id.is_(None),
                        FactRow.type.in_(
                            [
                                FactType.DATE.value,
                                FactType.PROMISE.value,
                                FactType.WISH.value,
                            ]
                        ),
                    )
                )
            ).all()
        )
        for frow in fact_rows:
            if (
                frow.trigger_date is None
                or frow.person_id is None
                or frow.record_id is None
                or frow.person_id not in non_silver_persons
            ):
                continue
            rid_str = str(frow.record_id)
            pid_str = str(frow.person_id)
            if (
                rid_str in used_source_record_strs
                or ("warm_milestone", rid_str) in seen_kind_record_keys
                or ("warm_milestone", pid_str, None) in seen_active_target_keys
            ):
                continue
            days_until = (frow.trigger_date - local_today).days
            if not (0 <= days_until <= 7):
                continue
            fcontent = self._container.cipher.decrypt_str(
                dek,
                frow.content_enc,
                user_id=frow.user_id,
                table="facts",
                column="content_enc",
                row_id=frow.id,
            ).strip()
            if not fcontent or _is_pure_dietary_or_taboo_text(fcontent):
                continue
            pname, ptier = non_silver_persons[frow.person_id]
            clean_fc = strip_forbidden_dev_jargon(fcontent[:40])
            candidates.append(
                SparkCandidate(
                    kind="warm_milestone",
                    person_id=pid_str,
                    circle_id=None,
                    tier=ptier,
                    is_pure_dietary_or_taboo_memo=False,
                    relationship_gain=0.90,
                    story_continuity=0.86,
                    interruption_cost=0.12,
                    title=f"近期节点：{pname} · {clean_fc[:20]}",
                    body=f"快到之前记下的{pname}节点（{frow.trigger_date.isoformat()}：{clean_fc}）啦。",
                    source_record_ids=(rid_str,),
                )
            )
            used_source_record_strs.add(rid_str)

        if not candidates:
            return

        selected = select_eligible_sparks(
            candidates,
            user_bar=user_bar,
            local_hour=local_now.hour,
            local_minute=local_now.minute,
            quiet_start_hour=22,
            quiet_start_minute=30,
            quiet_end_hour=8,
            quiet_end_minute=30,
            existing_open_today=existing_sparks_today,
            daily_cap=2,
        )
        if not selected:
            return

        for cand, utility in selected:
            spark_id = new_id()
            payload_enc = self._container.cipher.encrypt_json(
                dek,
                {"title": cand.title, "body": cand.body},
                user_id=scope.user_id,
                table="proactive_sparks",
                column="payload_enc",
                row_id=spark_id,
            )
            session.add(
                ProactiveSparkRow(
                    id=spark_id,
                    user_id=scope.user_id,
                    person_id=UUID(cand.person_id) if cand.person_id is not None else None,
                    circle_id=UUID(cand.circle_id) if cand.circle_id is not None else None,
                    kind=cand.kind,
                    status="open",
                    utility_score=utility,
                    source_record_ids=[UUID(srid) for srid in cand.source_record_ids],
                    payload_enc=payload_enc,
                    expires_at=now + timedelta(days=7),
                    created_at=now,
                )
            )
        await session.flush()

    async def list_sparks(
        self,
        *,
        scope: UserScope,
        status_filter: Literal["open", "engaged", "dismissed", "snoozed", "all"] = "open",
    ) -> SparkListResponse:
        now = self._container.clock.now()
        async with self._container.db.user_session(scope) as session:
            dek = await self._container.load_user_dek(session, scope)
            pref_row = await session.get(UserPreferenceRow, scope.user_id)
            await self._evaluate_and_persist_sparks_in_session(
                session,
                scope=scope,
                dek=dek,
                pref_row=pref_row,
                now=now,
            )
            bar = float(pref_row.proactive_interruption_bar) if pref_row is not None else 0.55

            hidden_person_ids = set(
                (
                    await session.scalars(
                        select(PersonRow.id).where(
                            PersonRow.user_id == scope.user_id,
                            (PersonRow.deleted_at.is_not(None))
                            | (PersonRow.archived_at.is_not(None))
                            | (PersonRow.state == PersonState.ARCHIVED.value)
                            | (PersonRow.tier == Tier.SILVER.value)
                            | (PersonRow.slug == UNASSIGNED_PERSON_SLUG),
                        )
                    )
                ).all()
            )
            all_circle_rows = list(
                (
                    await session.scalars(
                        select(SocialCircleRow).where(
                            SocialCircleRow.user_id == scope.user_id,
                        )
                    )
                ).all()
            )
            invalid_circle_ids = {
                crow.id
                for crow in all_circle_rows
                if crow.deleted_at is not None
                or any(mpid in hidden_person_ids for mpid in (crow.member_person_ids or ()))
            }
            invalid_record_conds = (RecordRow.deleted_at.is_not(None)) | (
                RecordRow.review_state == RecordReviewState.HELD.value
            )
            if hidden_person_ids:
                invalid_record_conds = invalid_record_conds | (
                    RecordRow.person_id.in_(list(hidden_person_ids))
                )
            invalid_record_ids = set(
                (
                    await session.scalars(
                        select(RecordRow.id).where(
                            RecordRow.user_id == scope.user_id,
                            invalid_record_conds,
                        )
                    )
                ).all()
            )

            stmt = select(ProactiveSparkRow).where(ProactiveSparkRow.user_id == scope.user_id)
            if status_filter != "all":
                stmt = stmt.where(ProactiveSparkRow.status == status_filter)
            stmt = stmt.order_by(
                ProactiveSparkRow.utility_score.desc(),
                ProactiveSparkRow.created_at.desc(),
            )
            rows = list((await session.scalars(stmt)).all())

            items: list[ProactiveSparkDto] = []
            for sp in rows:
                if sp.expires_at is not None and sp.expires_at <= now:
                    continue
                if sp.person_id is not None and sp.person_id in hidden_person_ids:
                    continue
                if sp.circle_id is not None and sp.circle_id in invalid_circle_ids:
                    continue
                if any(rid in invalid_record_ids for rid in (sp.source_record_ids or ())):
                    continue
                raw_payload = self._container.cipher.decrypt_json(
                    dek,
                    sp.payload_enc,
                    user_id=scope.user_id,
                    table="proactive_sparks",
                    column="payload_enc",
                    row_id=sp.id,
                )
                title = ""
                body = ""
                if isinstance(raw_payload, Mapping):
                    title = str(raw_payload.get("title") or "").strip()
                    body = str(raw_payload.get("body") or "").strip()
                items.append(
                    ProactiveSparkDto(
                        id=sp.id,
                        person_id=sp.person_id,
                        circle_id=sp.circle_id,
                        kind=sp.kind,
                        status=sp.status,
                        utility_score=sp.utility_score,
                        title=title or "近况顺口跟进",
                        body=body,
                        source_record_ids=list(sp.source_record_ids or ()),
                        feedback_action=sp.feedback_action,
                        expires_at=sp.expires_at,
                        resolved_at=sp.resolved_at,
                        created_at=sp.created_at,
                    )
                )
            return SparkListResponse(items=items, proactive_interruption_bar=bar)

    async def record_spark_feedback(
        self,
        *,
        scope: UserScope,
        spark_id: UUID,
        req: SparkFeedbackRequest,
        idem_key: str,
        route_path: str,
    ) -> SparkFeedbackResponse:
        req_hash = hash_request_payload(
            {
                "sparkId": str(spark_id),
                "action": req.action,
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
                return SparkFeedbackResponse.model_validate(hit.response_body)

            spark_row = await session.scalar(
                select(ProactiveSparkRow)
                .where(
                    ProactiveSparkRow.id == spark_id,
                    ProactiveSparkRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if spark_row is None:
                raise NotFoundError("Proactive spark not found")

            now = self._container.clock.now()
            pref_row = await session.scalar(
                select(UserPreferenceRow)
                .where(UserPreferenceRow.user_id == scope.user_id)
                .with_for_update()
            )
            if pref_row is None:
                pref_row = UserPreferenceRow(
                    user_id=scope.user_id,
                    proactive_interruption_bar=0.55,
                    timezone=self._container.settings.default_timezone,
                    version=1,
                    updated_at=now,
                )
                session.add(pref_row)
                await session.flush()

            prev_bar = round(float(pref_row.proactive_interruption_bar), 4)
            new_bar = adapt_interruption_bar(prev_bar, req.action)
            pref_row.proactive_interruption_bar = new_bar
            pref_row.version += 1
            pref_row.updated_at = now

            new_status = _SPARK_FEEDBACK_STATUS_MAP[req.action]
            spark_row.feedback_action = req.action
            spark_row.status = new_status
            spark_row.resolved_at = now
            await session.flush()

            resp = SparkFeedbackResponse(
                spark_id=spark_row.id,
                status=new_status,
                feedback_action=req.action,
                previous_interruption_bar=prev_bar,
                proactive_interruption_bar=new_bar,
                resolved_at=now,
            )
            assert idem_row is not None
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=resp.model_dump(mode="json", by_alias=True),
            )
            return resp

    # -------------------------------------------------------------------------
    # Action-Card Confirmation (`POST /companion/action-cards/{card_id}:apply`)
    # -------------------------------------------------------------------------

    async def apply_action_card(
        self,
        *,
        scope: UserScope,
        card_id: str,
        req: ApplyActionCardRequest | None,
        idem_key: str,
        route_path: str,
    ) -> ProposedActionCardDto:
        clean_card_id = card_id.strip()
        if not clean_card_id:
            raise ValidationFailedError("cardId cannot be blank")

        req_hash = hash_request_payload(
            {
                "cardId": clean_card_id,
                "editedBody": req.edited_body if req is not None else None,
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
                return ProposedActionCardDto.model_validate(hit.response_body)

            dek = await self._container.load_user_dek(session, scope)
            now = self._container.clock.now()
            msg_rows = list(
                (
                    await session.scalars(
                        select(ChatMessageRow)
                        .where(
                            ChatMessageRow.user_id == scope.user_id,
                            ChatMessageRow.proposed_cards_enc.is_not(None),
                        )
                        .order_by(ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc())
                        .with_for_update()
                    )
                ).all()
            )

            matched_msg: ChatMessageRow | None = None
            matched_cards: list[dict[str, Any]] = []
            matched_idx = -1

            for mrow in msg_rows:
                assert mrow.proposed_cards_enc is not None
                raw_cards = self._container.cipher.decrypt_json(
                    dek,
                    mrow.proposed_cards_enc,
                    user_id=scope.user_id,
                    table="chat_messages",
                    column="proposed_cards_enc",
                    row_id=mrow.id,
                )
                if not isinstance(raw_cards, list):
                    continue
                dict_cards = [dict(c) for c in raw_cards if isinstance(c, dict)]
                for idx, cdict in enumerate(dict_cards):
                    cid_val = str(cdict.get("cardId") or cdict.get("card_id") or "").strip()
                    if cid_val == clean_card_id:
                        matched_msg = mrow
                        matched_cards = dict_cards
                        matched_idx = idx
                        break
                if matched_msg is not None:
                    break

            if matched_msg is None or matched_idx < 0:
                raise NotFoundError("Proposed action card not found")
            if bool(matched_msg.excluded_from_context):
                raise ConflictError(
                    "Action card belongs to a forgotten conversation turn and cannot be applied"
                )

            card_dto = ProposedActionCardDto.model_validate(matched_cards[matched_idx])
            if not card_dto.taint_verified:
                raise ValidationFailedError("Untrusted action card cannot be applied")

            final_body = card_dto.preview_body
            if req is not None and req.edited_body is not None:
                final_body = strip_forbidden_dev_jargon(req.edited_body.strip()) or final_body

            created_fact_id: UUID | None = card_dto.created_fact_id
            if (
                card_dto.kind == "memory_edit"
                and card_dto.status != "applied"
                and created_fact_id is None
                and card_dto.target_person_ids
            ):
                try:
                    target_pid = UUID(card_dto.target_person_ids[0])
                except ValueError:
                    target_pid = None
                if target_pid is not None:
                    target_person = await require_person_row(session, scope, target_pid)
                    resolved_ft = FactType.PREFERENCE
                    if card_dto.memory_fact_type:
                        try:
                            resolved_ft = FactType(card_dto.memory_fact_type.lower())
                        except ValueError:
                            resolved_ft = FactType.PREFERENCE
                    resolved_pol = Polarity.NEUTRAL
                    if card_dto.memory_polarity:
                        try:
                            resolved_pol = Polarity(card_dto.memory_polarity.lower())
                        except ValueError:
                            resolved_pol = Polarity.NEUTRAL

                    fid = new_id()
                    frow = FactRow(
                        id=fid,
                        user_id=scope.user_id,
                        person_id=target_pid,
                        type=resolved_ft.value,
                        polarity=resolved_pol.value,
                        time_status=TimeStatus.CURRENT.value,
                        source_speaker=SourceSpeaker.USER_SELF.value,
                        content_enc=self._container.cipher.encrypt_str(
                            dek,
                            final_body,
                            user_id=scope.user_id,
                            table="facts",
                            column="content_enc",
                            row_id=fid,
                        ),
                        status=FactStatus.CONFIRMED.value,
                        created_by=CreatedBy.USER.value,
                        valid_at=now,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(frow)
                    await session.flush()
                    created_fact_id = fid
                    await rebuild_person_living_page_in_session(
                        session,
                        cipher=self._container.cipher,
                        dek=dek,
                        scope=scope,
                        person_row=target_person,
                        now=now,
                        bump_cursor=True,
                        force_resynthesize_facts=True,
                    )

            applied_dto = card_dto.model_copy(
                update={
                    "preview_body": final_body,
                    "status": "applied",
                    "applied_at": card_dto.applied_at or now,
                    "created_fact_id": created_fact_id,
                    "message_id": matched_msg.id,
                }
            )
            matched_cards[matched_idx] = applied_dto.model_dump(mode="json", by_alias=True)
            matched_msg.proposed_cards_enc = self._container.cipher.encrypt_json(
                dek,
                matched_cards,
                user_id=scope.user_id,
                table="chat_messages",
                column="proposed_cards_enc",
                row_id=matched_msg.id,
            )
            await session.flush()

            assert idem_row is not None
            await self._container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=applied_dto.model_dump(mode="json", by_alias=True),
            )
            return applied_dto
