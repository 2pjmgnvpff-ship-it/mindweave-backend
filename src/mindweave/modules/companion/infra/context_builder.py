"""Person-isolated AI ContextBuilder for Cupid Companion Chat (Invariant I1)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.ai.prompts.registry import PromptRegistry, RenderedPrompt
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ContextFactItem,
    ContextMaterialItem,
    ConversationTurn,
)
from mindweave.core.clock import to_user_local
from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.errors import NotFoundError
from mindweave.core.orm import (
    ChatMessageRow,
    ChatThreadRow,
    FactRow,
    InboxItemRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    ReminderRow,
    UserPreferenceRow,
)
from mindweave.modules.companion.domain.citation_processor import is_phantom_citation_person
from mindweave.modules.companion.domain.cupid_lorebook import (
    build_cupid_static_system_instruction,
    select_situational_exemplars,
)
from mindweave.modules.companion.domain.output_guard import sanitize_text
from mindweave.modules.companion.domain.tier_policy import (
    BudgetCandidateFact,
    trim_facts_to_token_budget,
)
from mindweave.modules.companion.domain.turn_director import (
    ThinkingLevel,
    compile_depth1_turn_director,
    infer_emotional_need,
)
from mindweave.modules.memory.domain.living_pages import (
    SoulPrefs,
    format_soul_prefs_hint,
)
from mindweave.shared.enums import (
    UNASSIGNED_PERSON_SLUG,
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    PendingReason,
    PersonState,
    RecordReviewState,
    ReminderStatus,
    SafetyCategory,
    Tier,
)
from mindweave.shared.pii import mask_hard_pii
from mindweave.shared.scopes import PersonScope, UserScope

PENDING_FACT_CONTEXT_TAG = "[新记待核对]"
SURPRISE_CONFIDENTIALITY_GUARDRAIL_TAG = (
    "[⚠️保密惊喜：向当事人起草群发/邀约微信话术时严禁剧透此惊喜或提及秘密筹备细节]"
)
_SURPRISE_CONFIDENTIAL_CUE_RE = re.compile(
    r"(?:偷偷|惊喜|别说漏嘴|说漏嘴|保密|背着|瞒着|暗中筹备|秘密准备|秘密筹备)"
)
_EXCLUDED_PENDING_REASONS: tuple[str, ...] = (
    PendingReason.EXTRACTION_FAILED.value,
    PendingReason.VENTING.value,
    PendingReason.AMBIGUOUS_PERSON.value,
    PendingReason.SPEAKER_UNKNOWN.value,
)
_PENDING_MIN_CONFIDENCE = 0.70


def _normalize_consumer_role_tag(raw_role: str) -> str:
    cleaned = raw_role.strip()
    if cleaned in ("手帐人物", "手账人物"):
        return "朋友"
    return cleaned


def _append_surprise_confidentiality_guardrail(text: str, *, extra_probe: str = "") -> str:
    if not text:
        return text
    if SURPRISE_CONFIDENTIALITY_GUARDRAIL_TAG in text:
        return text
    if _SURPRISE_CONFIDENTIAL_CUE_RE.search(text) or (
        extra_probe and _SURPRISE_CONFIDENTIAL_CUE_RE.search(extra_probe)
    ):
        return f"{text} {SURPRISE_CONFIDENTIALITY_GUARDRAIL_TAG}"
    return text


def _format_fact_temporal_anchor(
    rec_happened_on: date | None,
    fact_trigger_date: date | None,
) -> str | None:
    """Surface `FactRow.trigger_date` alongside `RecordRow.happened_on` instead of shadowing it."""
    if rec_happened_on is not None and fact_trigger_date is not None:
        rec_iso = rec_happened_on.isoformat()
        trig_iso = fact_trigger_date.isoformat()
        if rec_iso != trig_iso:
            return f"记录于 {rec_iso} | 计划/目标日期: {trig_iso}"
        return f"{rec_iso} (计划/目标日期: {trig_iso})"
    if fact_trigger_date is not None:
        return f"计划/目标日期: {fact_trigger_date.isoformat()}"
    if rec_happened_on is not None:
        return rec_happened_on.isoformat()
    return None


def _eligible_pending_fact_clause(user_id: UUID) -> Any:
    """SQLAlchemy predicate for GatePolicy/open-Inbox pending facts (excluding orphans, dismissed items, and noisy holds)."""
    linked_inbox_match = or_(
        and_(FactRow.record_id.is_not(None), InboxItemRow.record_id == FactRow.record_id),
        and_(
            FactRow.capture_id.is_not(None),
            InboxItemRow.capture_id == FactRow.capture_id,
        ),
    )
    has_open_inbox = exists(
        select(InboxItemRow.id).where(
            InboxItemRow.user_id == user_id,
            InboxItemRow.status == InboxItemStatus.OPEN.value,
            InboxItemRow.kind != InboxItemKind.VENTING_HOLD.value,
            linked_inbox_match,
        )
    )
    has_any_inbox = exists(
        select(InboxItemRow.id).where(
            InboxItemRow.user_id == user_id,
            linked_inbox_match,
        )
    )
    return and_(
        FactRow.status == FactStatus.PENDING.value,
        FactRow.invalid_at.is_(None),
        or_(
            FactRow.pending_reason.is_(None),
            FactRow.pending_reason.notin_(_EXCLUDED_PENDING_REASONS),
        ),
        or_(
            has_open_inbox,
            and_(
                FactRow.pending_reason.is_not(None),
                ~has_any_inbox,
                FactRow.confidence.is_not(None),
                FactRow.confidence >= _PENDING_MIN_CONFIDENCE,
            ),
        ),
    )


def _eligible_pending_record_clause(user_id: UUID) -> Any:
    """SQLAlchemy predicate for newly captured records backed by eligible pending facts or open Inbox."""
    has_eligible_pending_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == user_id,
            FactRow.record_id == RecordRow.id,
            _eligible_pending_fact_clause(user_id),
        )
    )
    has_open_record_inbox = exists(
        select(InboxItemRow.id).where(
            InboxItemRow.user_id == user_id,
            InboxItemRow.record_id == RecordRow.id,
            InboxItemRow.status == InboxItemStatus.OPEN.value,
            InboxItemRow.kind != InboxItemKind.VENTING_HOLD.value,
        )
    )
    return or_(has_eligible_pending_fact, has_open_record_inbox)


def _eligible_proposed_reminder_clause(user_id: UUID) -> Any:
    """SQLAlchemy predicate for proposed reminders linked to an active confirmed or eligible pending fact."""
    has_backing_fact = exists(
        select(FactRow.id).where(
            FactRow.user_id == user_id,
            FactRow.id == ReminderRow.fact_id,
            FactRow.invalid_at.is_(None),
            or_(
                FactRow.status == FactStatus.CONFIRMED.value,
                _eligible_pending_fact_clause(user_id),
            ),
        )
    )
    return and_(
        ReminderRow.status == ReminderStatus.PROPOSED.value,
        ReminderRow.fact_id.is_not(None),
        has_backing_fact,
    )


def _make_snippet(body: str, max_len: int = 80) -> str:
    compact = " ".join(body.split()).strip()
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _format_reminder_schedule(row: ReminderRow, tz_name: str) -> str:
    """Format a concise human-readable date/schedule label for an active ReminderRow."""
    next_date_str: str | None = None
    if row.next_fire_at is not None:
        next_date_str = to_user_local(row.next_fire_at, tz_name).date().isoformat()

    if row.is_lunar and row.target_month is not None and row.target_day is not None:
        leap_prefix = "闰" if row.is_leap_month else ""
        base = f"农历{leap_prefix}{row.target_month}月{row.target_day}日"
        if next_date_str:
            return f"{base}，下次提醒 {next_date_str}"
        return base
    if row.once_date is not None:
        return row.once_date.isoformat()
    if row.target_month is not None and row.target_day is not None:
        base = f"每年{row.target_month}月{row.target_day}日"
        if next_date_str:
            return f"{base}，下次提醒 {next_date_str}"
        return base
    return next_date_str or ""


_COMMA_AMOUNT_RE = re.compile(r"[¥￥]\s*([0-9]{1,3}(?:,[0-9]{3})+)(?:\.([0-9]{1,2}))?")
_GLOBAL_SINGLE_CHAR_CUES: frozenset[str] = frozenset(
    {"酒", "辣", "茶", "虾", "蟹", "奶", "糖", "猫", "狗", "烟", "租", "借", "欠", "还", "搬"}
)


def _enrich_global_search_cues(text: str) -> str:
    """Attach compact synonym cues for cross-friend retrieval (`戒酒 -> 不喝酒`, `¥1,800 -> 1800元`)."""
    extras: list[str] = []
    if ("戒酒" in text or "禁酒" in text or "不沾酒" in text) and "不喝酒" not in text:
        extras.append("不喝酒")
    if ("喉咙会痒" in text or "喉咙痒" in text or "起疹" in text) and "过敏" not in text:
        extras.append("过敏忌口")
    if "退租" in text and "搬家" not in text:
        extras.append("退租搬家")
    if ("借钱" in text or "借款" in text or "借了" in text) and "欠" not in text:
        extras.append("欠款待还")
    for m in _COMMA_AMOUNT_RE.finditer(text):
        plain_num = m.group(1).replace(",", "")
        frac = f".{m.group(2)}" if m.group(2) else ""
        norm_amt = f"{plain_num}{frac}元"
        if plain_num not in text:
            extras.append(norm_amt)
    if not extras:
        return text
    return f"{text}（{' · '.join(extras)}）"


def _score_global_relevance(query: str, candidate: str) -> int:
    clean_q = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", query)
    q_bigrams = {clean_q[i : i + 2] for i in range(max(0, len(clean_q) - 1))}
    q_ascii = {tok.lower() for tok in re.findall(r"[A-Za-z0-9_]{2,}", query)}
    cand_lower = candidate.lower()
    score = sum(2 for bg in q_bigrams if len(bg) == 2 and bg in candidate)
    score += sum(4 for tok in q_ascii if tok in cand_lower)
    for ch in _GLOBAL_SINGLE_CHAR_CUES:
        if ch in clean_q and ch in candidate:
            score += 2
    return score


_BUCKET_A_TYPES: frozenset[FactType] = frozenset(
    {FactType.TABOO, FactType.DATE, FactType.PREFERENCE, FactType.WISH}
)


_FACT_SHORT_LABEL: dict[FactType, str] = {
    FactType.TABOO: "忌",
    FactType.DATE: "期",
    FactType.WISH: "愿",
    FactType.PROMISE: "约",
    FactType.EVENT: "事",
}


def render_memguard_4bucket_markdown(
    *,
    person_name: str,
    tier: Tier,
    role_tag: str = "",
    traits: Sequence[str] = (),
    confirmed_facts: Sequence[ContextFactItem] = (),
    referenced_materials: Sequence[ContextMaterialItem] = (),
    active_reminders: Sequence[str] = (),
    rolling_summary: str | None = None,
    peer_card_bullets: Sequence[str] = (),
    is_global: bool = False,
) -> str:
    """Render `MemGuard` 4-bucket + `moeru-ai/airi` (`MIT`) flat Markdown bullets (`-28%+` tokens vs JSON)."""
    role_suffix = f"/{role_tag}" if role_tag else ""
    clean_traits = [tr.strip() for tr in traits if tr.strip()]
    bucket_a: list[str] = ["[Bucket A]"]
    if not is_global:
        trait_tail = f" {'；'.join(clean_traits)}" if clean_traits else ""
        bucket_a.append(f"- {person_name}({tier.value}{role_suffix}){trait_tail}")
    elif clean_traits:
        for tr in clean_traits:
            bucket_a.append(f"- {tr}")

    bucket_c: list[str] = ["[Bucket C]"]
    for fact in confirmed_facts:
        tag = _FACT_SHORT_LABEL.get(fact.fact_type, "")
        meta = " ".join(p for p in (fact.happened_on, tag) if p)
        prefix = f"{meta} " if meta else ""
        line = f"- [rec_{fact.record_id}] {prefix}{fact.content}"
        if fact.fact_type in _BUCKET_A_TYPES:
            bucket_a.append(line)
        else:
            bucket_c.append(line)

    for rem in active_reminders:
        if rem.strip():
            bucket_c.append(f"- 醒:{rem.strip()}")
    if rolling_summary and rolling_summary.strip():
        bucket_c.append(f"- 摘:{rolling_summary.strip()}")

    bucket_b: list[str] = ["[Bucket B]"]
    for pb in peer_card_bullets:
        if pb.strip():
            bucket_b.append(f"- {pb.strip()}")

    bucket_d: list[str] = ["[Bucket D]"]
    for mat in referenced_materials:
        m_date = f"{mat.happened_on} " if mat.happened_on else ""
        bucket_d.append(f"- [rec_{mat.record_id}] {m_date}{mat.title}:{mat.body}")

    return "\n".join([*bucket_a, *bucket_b, *bucket_c, *bucket_d])


def _distill_first_hand_peer_bullets(
    confirmed_facts: Sequence[ContextFactItem],
    referenced_materials: Sequence[ContextMaterialItem],
) -> list[str]:
    """Derive grounded `people-context` (`MIT`) contrast cues ONLY when `>= 2` distinct first-hand records exist."""
    distinct_recs: list[tuple[UUID, str]] = []
    seen_ids: set[UUID] = set()
    for f in confirmed_facts:
        if f.record_id not in seen_ids and f.content.strip():
            seen_ids.add(f.record_id)
            distinct_recs.append((f.record_id, f.content.strip()[:36]))
    for m in referenced_materials:
        if m.record_id not in seen_ids and m.title.strip():
            seen_ids.add(m.record_id)
            distinct_recs.append((m.record_id, m.title.strip()[:36]))
    if len(distinct_recs) < 2:
        return []
    (rid_1, snip_1), (rid_2, snip_2) = distinct_recs[0], distinct_recs[1]
    return [f"一手记录交叉锚点：{snip_1} [rec_{rid_1}]；{snip_2} [rec_{rid_2}]"]


@dataclass(frozen=True, slots=True)
class CitationRecordMeta:
    """Decrypted metadata for a single citable `RecordRow` within this turn's scope."""

    record_id: UUID
    kind: str
    title: str
    snippet: str
    happened_on: str | None = None
    person_id: UUID | None = None
    person_name: str | None = None


@dataclass(frozen=True, slots=True)
class BuiltCompanionContext:
    """Verified, tenant- & person-isolated (or global-user-scoped) companion prompt context."""

    scope: PersonScope
    person_name: str
    tier: Tier
    person_state: PersonState
    role_tag: str
    traits: list[str]
    chat_input: CompanionChatInput
    allowed_record_ids: frozenset[UUID]
    record_catalog: dict[UUID, CitationRecordMeta]
    timezone: str
    late_night_care_enabled: bool
    short_memo: str = ""
    context_sub: str = ""
    active_reminders: list[str] = field(default_factory=list)
    is_global: bool = False
    global_person_aliases: dict[str, tuple[UUID, str]] = field(default_factory=dict)
    global_person_tiers: dict[UUID, Tier] = field(default_factory=dict)
    contains_silver_context: bool = False
    prompt_id: str = "ask_relationship"
    memguard_markdown: str = ""
    situational_exemplars: str = ""
    turn_director: str = ""
    thinking_level: ThinkingLevel = "medium"
    emotional_need: str = "subtext_decode"
    system_instruction: str = ""
    has_peer_card: bool = False
    soul_prefs_hint: str = ""

    def to_prompt_variables(self) -> dict[str, Any]:
        """Build Jinja2 prompt variables with 4-bucket flat Markdown, CCv3 Lorebook, and @@depth 1 director."""
        turns_arr = [{"role": t.role, "content": t.content} for t in self.chat_input.recent_turns]
        return {
            "tier": self.tier.value,
            "is_global": self.is_global,
            "flat_memory_markdown": self.memguard_markdown,
            "situational_exemplars": self.situational_exemplars,
            "turn_director": self.turn_director,
            "rolling_summary": self.chat_input.rolling_summary,
            "recent_turns_json": turns_arr,
            "safety_override": self.chat_input.safety_override.value,
            "user_query": self.chat_input.user_message,
        }

    def render_prompt(self, registry: PromptRegistry) -> RenderedPrompt:
        """Render `ask_relationship` or `ask_global_circle` using flat-Markdown MemGuard & @@depth 1 anchor."""
        return registry.render(self.prompt_id, **self.to_prompt_variables())


class ContextBuilder:
    """Builds `CompanionChatInput` strictly scoped to `PersonScope(user_id, person_id)`.

    Every SQL query explicitly binds `user_id == scope.user_id` AND `person_id == scope.person_id`
    (on top of PostgreSQL RLS) and physically excludes pending/rejected/superseded facts,
    soft-deleted records, and held venting records (`review_state == 'held'`).
    """

    def __init__(
        self,
        cipher: EnvelopeCipher,
        *,
        default_timezone: str = "Asia/Shanghai",
        max_fact_tokens: int = 4000,
        max_fact_chars: int = 6000,
        max_auto_materials: int = 12,
        max_material_chars: int = 4000,
        max_active_reminders: int = 8,
        recent_turn_limit: int = 12,
    ) -> None:
        self._cipher = cipher
        self._default_timezone = default_timezone
        self._max_fact_tokens = max_fact_tokens
        self._max_fact_chars = max_fact_chars
        self._max_auto_materials = max_auto_materials
        self._max_material_chars = max_material_chars
        self._max_active_reminders = max_active_reminders
        self._recent_turn_limit = recent_turn_limit

    def _extract_soul_prefs_hint(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        pref_row: UserPreferenceRow | None,
    ) -> str:
        if pref_row is None or pref_row.cupid_soul_prefs_enc is None:
            return ""
        raw_prefs = self._cipher.decrypt_json(
            dek,
            pref_row.cupid_soul_prefs_enc,
            user_id=user_id,
            table="user_preferences",
            column="cupid_soul_prefs_enc",
            row_id=user_id,
        )
        if not isinstance(raw_prefs, Mapping):
            return ""
        try:
            prefs = SoulPrefs.model_validate(dict(raw_prefs))
        except Exception:
            return ""
        return format_soul_prefs_hint(prefs)

    def _decrypt_record_meta(
        self,
        *,
        scope: PersonScope,
        dek: bytes,
        rec: RecordRow,
    ) -> tuple[str, str, str]:
        title = self._cipher.decrypt_str(
            dek,
            rec.title_enc,
            user_id=scope.user_id,
            table="records",
            column="title_enc",
            row_id=rec.id,
        )
        body = self._cipher.decrypt_str(
            dek,
            rec.body_enc,
            user_id=scope.user_id,
            table="records",
            column="body_enc",
            row_id=rec.id,
        )
        if rec.snippet_enc is not None:
            snippet = self._cipher.decrypt_str(
                dek,
                rec.snippet_enc,
                user_id=scope.user_id,
                table="records",
                column="snippet_enc",
                row_id=rec.id,
            )
        else:
            snippet = _make_snippet(body)

        clean_title = sanitize_text(title, allow_empty=True).cleaned_text or "手帐便签"
        clean_snippet = sanitize_text(snippet, allow_empty=True).cleaned_text
        return clean_title, body, clean_snippet

    async def build(
        self,
        session: AsyncSession,
        *,
        scope: PersonScope,
        dek: bytes,
        user_message: str,
        referenced_material_ids: Sequence[UUID] = (),
        safety_override: SafetyCategory = SafetyCategory.NORMAL,
        exclude_message_id: UUID | None = None,
    ) -> BuiltCompanionContext:
        # 1. Verify PersonRow strictly belongs to (scope.user_id, scope.person_id), not deleted & not unassigned
        person_row = await session.scalar(
            select(PersonRow).where(
                PersonRow.user_id == scope.user_id,
                PersonRow.id == scope.person_id,
                PersonRow.deleted_at.is_(None),
                PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
            )
        )
        if person_row is None:
            raise NotFoundError("Person not found")

        tier = Tier.from_any(person_row.tier)
        person_state = PersonState(person_row.state)
        person_name = self._cipher.decrypt_str(
            dek,
            person_row.display_name_enc,
            user_id=scope.user_id,
            table="persons",
            column="display_name_enc",
            row_id=person_row.id,
        )
        role_tag = _normalize_consumer_role_tag(
            self._cipher.decrypt_str(
                dek,
                person_row.role_tag_enc,
                user_id=scope.user_id,
                table="persons",
                column="role_tag_enc",
                row_id=person_row.id,
            )
            if person_row.role_tag_enc is not None
            else ""
        )
        raw_context_sub = (
            self._cipher.decrypt_str(
                dek,
                person_row.context_sub_enc,
                user_id=scope.user_id,
                table="persons",
                column="context_sub_enc",
                row_id=person_row.id,
            )
            if person_row.context_sub_enc is not None
            else ""
        )
        context_sub = sanitize_text(raw_context_sub, allow_empty=True).cleaned_text
        raw_short_memo = (
            self._cipher.decrypt_str(
                dek,
                person_row.short_memo_enc,
                user_id=scope.user_id,
                table="persons",
                column="short_memo_enc",
                row_id=person_row.id,
            )
            if person_row.short_memo_enc is not None
            else ""
        )
        short_memo = sanitize_text(raw_short_memo, allow_empty=True).cleaned_text
        traits: list[str] = []
        if person_row.traits_enc is not None:
            raw_traits = self._cipher.decrypt_json(
                dek,
                person_row.traits_enc,
                user_id=scope.user_id,
                table="persons",
                column="traits_enc",
                row_id=person_row.id,
            )
            if isinstance(raw_traits, list):
                traits = [
                    str(item) for item in raw_traits if isinstance(item, str) and item.strip()
                ]

        # Load user preferences (timezone, late-night care flag, & Cupid SoulPrefs)
        pref_row = await session.scalar(
            select(UserPreferenceRow).where(UserPreferenceRow.user_id == scope.user_id)
        )
        tz_name = pref_row.timezone if pref_row is not None else self._default_timezone
        late_night_care_enabled = pref_row.late_night_care_enabled if pref_row is not None else True
        raw_soul_hint = self._extract_soul_prefs_hint(
            user_id=scope.user_id,
            dek=dek,
            pref_row=pref_row,
        )
        masked_soul_hint = mask_hard_pii(raw_soul_hint).masked_text if raw_soul_hint else ""

        is_phantom_or_archived = is_phantom_citation_person(
            person_name,
            person_deleted=(person_row.deleted_at is not None),
            person_archived=(
                person_row.archived_at is not None or person_state is PersonState.ARCHIVED
            ),
        )
        allow_pending_for_person = (tier is not Tier.SILVER) and (not is_phantom_or_archived)

        # 2. Verify EVERY requested referenced_material_id belongs to (scope.user_id, scope.person_id)
        #    and is neither soft-deleted nor held in venting quarantine (blocks cross-person injection!)
        dedup_ref_ids = list(dict.fromkeys(referenced_material_ids))
        referenced_materials: list[ContextMaterialItem] = []
        record_catalog: dict[UUID, CitationRecordMeta] = {}
        decrypted_rec_text_by_id: dict[UUID, str] = {}
        used_material_chars = 0

        if dedup_ref_ids:
            ref_rows = (
                await session.scalars(
                    select(RecordRow).where(
                        RecordRow.user_id == scope.user_id,
                        RecordRow.person_id == scope.person_id,
                        RecordRow.id.in_(dedup_ref_ids),
                        RecordRow.deleted_at.is_(None),
                        RecordRow.review_state != RecordReviewState.HELD.value,
                    )
                )
            ).all()
            ref_by_id = {r.id: r for r in ref_rows}
            if len(ref_by_id) != len(dedup_ref_ids):
                raise NotFoundError(
                    "One or more referenced materials do not exist or do not belong to this person"
                )

            for mid in dedup_ref_ids:
                rec = ref_by_id[mid]
                clean_title, body, clean_snippet = self._decrypt_record_meta(
                    scope=scope, dek=dek, rec=rec
                )
                decrypted_rec_text_by_id[rec.id] = f"{clean_title} {body}"
                happened_str = rec.happened_on.isoformat() if rec.happened_on is not None else None
                if not is_phantom_or_archived:
                    record_catalog[rec.id] = CitationRecordMeta(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=clean_title,
                        snippet=clean_snippet,
                        happened_on=happened_str,
                        person_id=scope.person_id,
                        person_name=person_name,
                    )
                guarded_body = _append_surprise_confidentiality_guardrail(
                    body,
                    extra_probe=clean_title,
                )
                masked_title = mask_hard_pii(clean_title).masked_text
                masked_body = mask_hard_pii(guarded_body).masked_text
                referenced_materials.append(
                    ContextMaterialItem(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=masked_title,
                        body=masked_body,
                        happened_on=happened_str,
                    )
                )
                used_material_chars += len(masked_title) + len(masked_body)

        # 2b. Auto-fill recent & favorited confirmed/eligible-pending scrapbook materials up to budget
        if self._max_auto_materials > 0:
            has_any_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == scope.user_id,
                    FactRow.record_id == RecordRow.id,
                )
            )
            has_active_confirmed_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == scope.user_id,
                    FactRow.person_id == scope.person_id,
                    FactRow.record_id == RecordRow.id,
                    FactRow.status == FactStatus.CONFIRMED.value,
                    FactRow.invalid_at.is_(None),
                )
            )
            rec_fact_gate = (
                or_(
                    ~has_any_fact,
                    has_active_confirmed_fact,
                    _eligible_pending_record_clause(scope.user_id),
                )
                if allow_pending_for_person
                else or_(~has_any_fact, has_active_confirmed_fact)
            )
            auto_rec_stmt = select(RecordRow).where(
                RecordRow.user_id == scope.user_id,
                RecordRow.person_id == scope.person_id,
                RecordRow.deleted_at.is_(None),
                RecordRow.review_state != RecordReviewState.HELD.value,
                rec_fact_gate,
            )
            if dedup_ref_ids:
                auto_rec_stmt = auto_rec_stmt.where(RecordRow.id.notin_(dedup_ref_ids))

            auto_rec_rows = (
                await session.scalars(
                    auto_rec_stmt.order_by(
                        RecordRow.is_favorite.desc(),
                        RecordRow.pinned.desc(),
                        RecordRow.happened_on.desc().nulls_last(),
                        RecordRow.created_at.desc(),
                        RecordRow.id.desc(),
                    ).limit(self._max_auto_materials)
                )
            ).all()

            for rec in auto_rec_rows:
                if rec.id in record_catalog:
                    continue
                clean_title, body, clean_snippet = self._decrypt_record_meta(
                    scope=scope, dek=dek, rec=rec
                )
                decrypted_rec_text_by_id[rec.id] = f"{clean_title} {body}"
                body_excerpt = _append_surprise_confidentiality_guardrail(
                    _make_snippet(body, max_len=500),
                    extra_probe=clean_title,
                )
                masked_title = mask_hard_pii(clean_title).masked_text
                masked_body = mask_hard_pii(body_excerpt).masked_text
                item_chars = len(masked_title) + len(masked_body)
                if (
                    used_material_chars > 0
                    and used_material_chars + item_chars > self._max_material_chars
                ):
                    continue
                happened_str = rec.happened_on.isoformat() if rec.happened_on is not None else None
                if not is_phantom_or_archived:
                    record_catalog[rec.id] = CitationRecordMeta(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=clean_title,
                        snippet=clean_snippet,
                        happened_on=happened_str,
                        person_id=scope.person_id,
                        person_name=person_name,
                    )
                referenced_materials.append(
                    ContextMaterialItem(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=masked_title,
                        body=masked_body,
                        happened_on=happened_str,
                    )
                )
                used_material_chars += item_chars

        # 3. Query confirmed + (for non-Silver active/provisional contacts) eligible pending facts!
        fact_status_cond = (
            or_(
                FactRow.status == FactStatus.CONFIRMED.value,
                _eligible_pending_fact_clause(scope.user_id),
            )
            if allow_pending_for_person
            else (FactRow.status == FactStatus.CONFIRMED.value)
        )
        fact_stmt = (
            select(FactRow, RecordRow)
            .outerjoin(
                RecordRow,
                and_(
                    FactRow.record_id == RecordRow.id,
                    RecordRow.user_id == scope.user_id,
                    RecordRow.person_id == scope.person_id,
                ),
            )
            .where(
                FactRow.user_id == scope.user_id,
                FactRow.person_id == scope.person_id,
                fact_status_cond,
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

        candidate_facts: list[BudgetCandidateFact] = []
        fact_backing_records: dict[UUID, RecordRow] = {}
        fact_raw_dates: dict[UUID, str | None] = {}

        for fact_row, rec_row in fact_pairs:
            raw_content = self._cipher.decrypt_str(
                dek,
                fact_row.content_enc,
                user_id=scope.user_id,
                table="facts",
                column="content_enc",
                row_id=fact_row.id,
            )
            if (
                fact_row.status == FactStatus.PENDING.value
                and PENDING_FACT_CONTEXT_TAG not in raw_content
            ):
                content = f"{PENDING_FACT_CONTEXT_TAG} {raw_content}"
            else:
                content = raw_content

            rec_probe = ""
            if rec_row is not None:
                if rec_row.id not in decrypted_rec_text_by_id:
                    ct, cb, _cs = self._decrypt_record_meta(scope=scope, dek=dek, rec=rec_row)
                    decrypted_rec_text_by_id[rec_row.id] = f"{ct} {cb}"
                rec_probe = decrypted_rec_text_by_id.get(rec_row.id, "")
            content = _append_surprise_confidentiality_guardrail(content, extra_probe=rec_probe)

            fact_happened_str = _format_fact_temporal_anchor(
                rec_row.happened_on if rec_row is not None else None,
                fact_row.trigger_date,
            )
            fact_raw_dates[fact_row.id] = (
                rec_row.happened_on.isoformat()
                if rec_row is not None and rec_row.happened_on is not None
                else (
                    fact_row.trigger_date.isoformat() if fact_row.trigger_date is not None else None
                )
            )

            effective_rec_id = rec_row.id if rec_row is not None else fact_row.id
            if rec_row is not None:
                fact_backing_records[rec_row.id] = rec_row

            candidate_facts.append(
                BudgetCandidateFact(
                    fact_id=fact_row.id,
                    record_id=effective_rec_id,
                    fact_type=FactType(fact_row.type),
                    content=content,
                    happened_on=fact_happened_str,
                )
            )

        # 4. Token-budget trimming (~4,000 tokens / ~6,000 chars): taboo/date/promise ALWAYS first!
        trimmed_facts = trim_facts_to_token_budget(
            candidate_facts,
            max_tokens=self._max_fact_tokens,
            max_chars=self._max_fact_chars,
        )

        confirmed_fact_items: list[ContextFactItem] = []
        for tf in trimmed_facts:
            confirmed_fact_items.append(
                ContextFactItem(
                    record_id=tf.record_id,
                    fact_id=tf.fact_id,
                    fact_type=tf.fact_type,
                    content=mask_hard_pii(tf.content).masked_text,
                    happened_on=tf.happened_on,
                )
            )
            backing_rec = fact_backing_records.get(tf.record_id)
            if (
                not is_phantom_or_archived
                and backing_rec is not None
                and backing_rec.id not in record_catalog
            ):
                clean_title, _body, clean_snippet = self._decrypt_record_meta(
                    scope=scope, dek=dek, rec=backing_rec
                )
                record_catalog[backing_rec.id] = CitationRecordMeta(
                    record_id=backing_rec.id,
                    kind=backing_rec.kind,
                    title=clean_title,
                    snippet=clean_snippet,
                    happened_on=(
                        backing_rec.happened_on.isoformat()
                        if backing_rec.happened_on is not None
                        else fact_raw_dates.get(tf.fact_id)
                    ),
                    person_id=scope.person_id,
                    person_name=person_name,
                )

        # 4b. Load active (+ eligible fact-backed proposed) upcoming reminders scoped to person
        active_reminders: list[str] = []
        if self._max_active_reminders > 0:
            rem_status_cond = (
                or_(
                    ReminderRow.status == ReminderStatus.ACTIVE.value,
                    _eligible_proposed_reminder_clause(scope.user_id),
                )
                if allow_pending_for_person
                else (ReminderRow.status == ReminderStatus.ACTIVE.value)
            )
            rem_rows = (
                await session.scalars(
                    select(ReminderRow)
                    .where(
                        ReminderRow.user_id == scope.user_id,
                        ReminderRow.person_id == scope.person_id,
                        rem_status_cond,
                    )
                    .order_by(
                        ReminderRow.next_fire_at.asc().nulls_last(),
                        ReminderRow.created_at.desc(),
                        ReminderRow.id.desc(),
                    )
                    .limit(self._max_active_reminders)
                )
            ).all()
            for rem_row in rem_rows:
                raw_rem_title = self._cipher.decrypt_str(
                    dek,
                    rem_row.title_enc,
                    user_id=scope.user_id,
                    table="reminders",
                    column="title_enc",
                    row_id=rem_row.id,
                )
                clean_rem_title = sanitize_text(raw_rem_title, allow_empty=True).cleaned_text
                if not clean_rem_title:
                    continue
                if rem_row.status == ReminderStatus.PROPOSED.value:
                    clean_rem_title = f"{PENDING_FACT_CONTEXT_TAG} {clean_rem_title}"
                schedule_label = _format_reminder_schedule(rem_row, tz_name)
                entry = _append_surprise_confidentiality_guardrail(
                    f"{clean_rem_title}（{schedule_label}）" if schedule_label else clean_rem_title
                )
                if entry not in active_reminders:
                    active_reminders.append(entry)

        # 5. Load ChatThreadRow rolling summary + last 12 ChatMessageRow turns for (user_id, person_id)
        thread_row = await session.scalar(
            select(ChatThreadRow).where(
                ChatThreadRow.user_id == scope.user_id,
                ChatThreadRow.person_id == scope.person_id,
            )
        )
        rolling_summary: str | None = None
        if thread_row is not None and thread_row.rolling_summary_enc is not None:
            raw_summary = self._cipher.decrypt_str(
                dek,
                thread_row.rolling_summary_enc,
                user_id=scope.user_id,
                table="chat_threads",
                column="rolling_summary_enc",
                row_id=thread_row.id,
            )
            rolling_summary = mask_hard_pii(raw_summary).masked_text

        recent_stmt = select(ChatMessageRow).where(
            ChatMessageRow.user_id == scope.user_id,
            ChatMessageRow.person_id == scope.person_id,
            ChatMessageRow.excluded_from_context.is_(False),
        )
        if exclude_message_id is not None:
            recent_stmt = recent_stmt.where(ChatMessageRow.id != exclude_message_id)

        recent_msg_rows = list(
            (
                await session.scalars(
                    recent_stmt.order_by(
                        ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc()
                    ).limit(self._recent_turn_limit)
                )
            ).all()
        )
        recent_msg_rows.reverse()

        recent_turns: list[ConversationTurn] = []
        for mrow in recent_msg_rows:
            turn_text = self._cipher.decrypt_str(
                dek,
                mrow.content_enc,
                user_id=scope.user_id,
                table="chat_messages",
                column="content_enc",
                row_id=mrow.id,
            )
            recent_turns.append(
                ConversationTurn(
                    role=mrow.role,
                    content=mask_hard_pii(turn_text).masked_text,
                )
            )

        prompt_traits: list[str] = [mask_hard_pii(t).masked_text for t in traits]
        if context_sub:
            ctx_entry = f"关系背景：{mask_hard_pii(context_sub).masked_text}"
            if ctx_entry not in prompt_traits:
                prompt_traits.append(ctx_entry)
        if short_memo:
            guarded_memo = _append_surprise_confidentiality_guardrail(short_memo)
            memo_entry = f"人物备注：{mask_hard_pii(guarded_memo).masked_text}"
            if memo_entry not in prompt_traits:
                prompt_traits.append(memo_entry)
        for rem_entry in active_reminders:
            labeled_rem = f"近期提醒：{mask_hard_pii(rem_entry).masked_text}"
            if labeled_rem not in prompt_traits:
                prompt_traits.append(labeled_rem)

        chat_input = CompanionChatInput(
            person_id=scope.person_id,
            person_name=mask_hard_pii(person_name).masked_text,
            tier=tier,
            role_tag=mask_hard_pii(role_tag).masked_text,
            traits=prompt_traits,
            confirmed_facts=confirmed_fact_items,
            referenced_materials=referenced_materials,
            rolling_summary=rolling_summary,
            recent_turns=recent_turns,
            user_message=mask_hard_pii(user_message).masked_text,
            safety_override=safety_override,
            soul_prefs_hint=masked_soul_hint,
        )

        peer_bullets = _distill_first_hand_peer_bullets(
            confirmed_fact_items,
            referenced_materials,
        )
        masked_reminders = [mask_hard_pii(r).masked_text for r in active_reminders]
        memguard_md = render_memguard_4bucket_markdown(
            person_name=chat_input.person_name,
            tier=tier,
            role_tag=chat_input.role_tag,
            traits=prompt_traits,
            confirmed_facts=confirmed_fact_items,
            referenced_materials=referenced_materials,
            active_reminders=masked_reminders,
            rolling_summary=rolling_summary,
            peer_card_bullets=peer_bullets,
            is_global=False,
        )
        recent_ctx = "\n".join(f"{t.role}: {t.content}" for t in recent_turns[-4:])
        situational_md = select_situational_exemplars(
            chat_input.user_message,
            tier=tier.value,
            recent_context=recent_ctx,
            max_entries=2,
        )
        emotional_need = infer_emotional_need(
            chat_input.user_message,
            tier=tier,
            is_global=False,
        )
        director_block, thinking_lvl = compile_depth1_turn_director(
            emotional_need=emotional_need,
            tier=tier.value,
            person_name=chat_input.person_name,
            has_peer_card=bool(peer_bullets),
            turn_count=len(recent_turns),
            is_global=False,
            evidence_count=len(record_catalog),
        )
        static_sys = build_cupid_static_system_instruction(tier=tier.value, is_global=False)
        if masked_soul_hint:
            static_sys = f"{static_sys}\n\n# User Soul Preferences\n{masked_soul_hint}"

        return BuiltCompanionContext(
            scope=scope,
            person_name=person_name,
            tier=tier,
            person_state=person_state,
            role_tag=role_tag,
            traits=traits,
            chat_input=chat_input,
            allowed_record_ids=frozenset(record_catalog.keys()),
            record_catalog=record_catalog,
            timezone=tz_name,
            late_night_care_enabled=late_night_care_enabled,
            short_memo=short_memo,
            context_sub=context_sub,
            active_reminders=active_reminders,
            prompt_id="ask_relationship",
            memguard_markdown=memguard_md,
            situational_exemplars=situational_md,
            turn_director=director_block,
            thinking_level=thinking_lvl,
            emotional_need=emotional_need,
            system_instruction=static_sys,
            has_peer_card=bool(peer_bullets),
            soul_prefs_hint=raw_soul_hint,
        )

    async def build_global(
        self,
        session: AsyncSession,
        *,
        user_scope: UserScope,
        global_anchor_id: UUID,
        dek: bytes,
        user_message: str,
        referenced_material_ids: Sequence[UUID] = (),
        safety_override: SafetyCategory = SafetyCategory.NORMAL,
        exclude_message_id: UUID | None = None,
        include_silver: bool = False,
    ) -> BuiltCompanionContext:
        """Build cross-friend `CompanionChatInput` strictly scoped to `user_scope.user_id` (`UX-P0-09`)."""
        global_scope = user_scope.person(global_anchor_id)
        pref_row = await session.scalar(
            select(UserPreferenceRow).where(UserPreferenceRow.user_id == user_scope.user_id)
        )
        tz_name = pref_row.timezone if pref_row is not None else self._default_timezone
        late_night_care_enabled = pref_row.late_night_care_enabled if pref_row is not None else True
        raw_global_soul_hint = self._extract_soul_prefs_hint(
            user_id=user_scope.user_id,
            dek=dek,
            pref_row=pref_row,
        )
        masked_global_soul_hint = (
            mask_hard_pii(raw_global_soul_hint).masked_text if raw_global_soul_hint else ""
        )

        vault_locked = bool(pref_row is not None and pref_row.app_lock_enabled)
        effective_include_silver = bool(include_silver and not vault_locked)

        person_rows = list(
            (
                await session.scalars(
                    select(PersonRow)
                    .where(
                        PersonRow.user_id == user_scope.user_id,
                        PersonRow.deleted_at.is_(None),
                        PersonRow.archived_at.is_(None),
                        PersonRow.state != PersonState.ARCHIVED.value,
                        PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                    )
                    .order_by(PersonRow.rank.asc(), PersonRow.id.asc())
                )
            ).all()
        )
        person_by_id: dict[UUID, PersonRow] = {}
        person_names: dict[UUID, str] = {}
        person_roles: dict[UUID, str] = {}
        person_tiers: dict[UUID, Tier] = {}
        person_aliases: dict[str, tuple[UUID, str]] = {}
        prompt_traits: list[str] = []
        contains_silver_context = False

        for prow in person_rows:
            pname = self._cipher.decrypt_str(
                dek,
                prow.display_name_enc,
                user_id=user_scope.user_id,
                table="persons",
                column="display_name_enc",
                row_id=prow.id,
            ).strip()
            if is_phantom_citation_person(
                pname,
                person_deleted=(prow.deleted_at is not None),
                person_archived=(
                    prow.archived_at is not None or prow.state == PersonState.ARCHIVED.value
                ),
            ):
                continue

            prole = _normalize_consumer_role_tag(
                self._cipher.decrypt_str(
                    dek,
                    prow.role_tag_enc,
                    user_id=user_scope.user_id,
                    table="persons",
                    column="role_tag_enc",
                    row_id=prow.id,
                ).strip()
                if prow.role_tag_enc is not None
                else ""
            )
            pmemo = (
                sanitize_text(
                    self._cipher.decrypt_str(
                        dek,
                        prow.short_memo_enc,
                        user_id=user_scope.user_id,
                        table="persons",
                        column="short_memo_enc",
                        row_id=prow.id,
                    ),
                    allow_empty=True,
                ).cleaned_text
                if prow.short_memo_enc is not None
                else ""
            )
            ptraits: list[str] = []
            if prow.traits_enc is not None:
                raw_tr = self._cipher.decrypt_json(
                    dek,
                    prow.traits_enc,
                    user_id=user_scope.user_id,
                    table="persons",
                    column="traits_enc",
                    row_id=prow.id,
                )
                if isinstance(raw_tr, list):
                    ptraits = [str(x).strip() for x in raw_tr if isinstance(x, str) and x.strip()]

            ptier = Tier.from_any(prow.tier)
            person_by_id[prow.id] = prow
            person_names[prow.id] = pname
            person_roles[prow.id] = prole
            person_tiers[prow.id] = ptier
            if pname:
                person_aliases[pname.lower()] = (prow.id, pname)

            # P0-03 (2B): Never pre-load Tier.SILVER profiles into Round-1 global prompt context
            # unless explicitly unlocked (`effective_include_silver=True`); locked Silver vault
            # (`app_lock_enabled=True`) also enforces 100% Silver exclusion!
            if ptier is Tier.SILVER and not effective_include_silver:
                continue
            if ptier is Tier.SILVER:
                contains_silver_context = True

            summary_bits: list[str] = []
            if prole:
                summary_bits.append(prole)
            if ptraits:
                summary_bits.append("、".join(ptraits[:4]))
            if pmemo:
                summary_bits.append(
                    _append_surprise_confidentiality_guardrail(
                        _enrich_global_search_cues(pmemo[:80])
                    )
                )
            if summary_bits:
                tier_tag = " · 边界留痕" if ptier is Tier.SILVER else ""
                line = f"人物档案：{pname}{tier_tag}（{'；'.join(summary_bits)}）"
                prompt_traits.append(mask_hard_pii(line).masked_text)

        if person_by_id:
            alias_rows = (
                await session.scalars(
                    select(PersonAliasRow).where(
                        PersonAliasRow.user_id == user_scope.user_id,
                        PersonAliasRow.person_id.in_(list(person_by_id.keys())),
                    )
                )
            ).all()
            for arow in alias_rows:
                atext = self._cipher.decrypt_str(
                    dek,
                    arow.alias_enc,
                    user_id=user_scope.user_id,
                    table="person_aliases",
                    column="alias_enc",
                    row_id=arow.id,
                ).strip()
                pname = person_names.get(arow.person_id, "")
                if (
                    atext
                    and pname
                    and not is_phantom_citation_person(atext)
                    and atext.lower() not in person_aliases
                ):
                    person_aliases[atext.lower()] = (arow.person_id, pname)

        active_person_ids = list(person_by_id.keys())
        non_silver_person_ids = [
            pid for pid in active_person_ids if person_tiers.get(pid) is not Tier.SILVER
        ]
        preload_person_ids = (
            active_person_ids if effective_include_silver else non_silver_person_ids
        )
        ref_allowed_person_ids = non_silver_person_ids if vault_locked else active_person_ids
        record_catalog: dict[UUID, CitationRecordMeta] = {}
        decrypted_global_rec_probe: dict[UUID, str] = {}
        referenced_materials: list[ContextMaterialItem] = []
        confirmed_fact_items: list[ContextFactItem] = []
        active_reminders: list[str] = []

        def _prefix_with_person(pname: str, text: str) -> str:
            if not pname:
                return text
            if (
                text.startswith(f"【{pname}】")
                or text.startswith(f"{pname}：")
                or text.startswith(pname)
            ):
                return text
            return f"【{pname}】{text}"

        def _decrypt_global_record(rec: RecordRow, pname: str) -> tuple[str, str, str]:
            pscope = user_scope.person(rec.person_id)
            clean_title, body, clean_snippet = self._decrypt_record_meta(
                scope=pscope, dek=dek, rec=rec
            )
            if rec.card_meta_enc is not None:
                dec_meta = self._cipher.decrypt_json(
                    dek,
                    rec.card_meta_enc,
                    user_id=user_scope.user_id,
                    table="records",
                    column="card_meta_enc",
                    row_id=rec.id,
                )
                if isinstance(dec_meta, dict):
                    msgs = dec_meta.get("messages")
                    if isinstance(msgs, list):
                        bubble_lines = [
                            str(m.get("text") or "").strip()
                            for m in msgs[:12]
                            if isinstance(m, dict) and str(m.get("text") or "").strip()
                        ]
                        if bubble_lines:
                            joined_bubbles = " / ".join(bubble_lines)
                            if joined_bubbles not in body:
                                body = f"{body} {joined_bubbles}".strip()
                    back_text = dec_meta.get("backText")
                    if isinstance(back_text, str) and back_text.strip() and back_text not in body:
                        body = f"{body} {back_text.strip()}".strip()
            catalog_title = (
                clean_title if clean_title.startswith(f"{pname} ·") else f"{pname} · {clean_title}"
            )
            return catalog_title, body, clean_snippet or _make_snippet(body)

        # 1. Verify any explicitly attached referenced_material_ids belong to this user's active contacts
        dedup_ref_ids = list(dict.fromkeys(referenced_material_ids))
        used_material_chars = 0
        if dedup_ref_ids:
            if not ref_allowed_person_ids:
                raise NotFoundError("Referenced material not found")
            ref_rows = (
                await session.scalars(
                    select(RecordRow).where(
                        RecordRow.user_id == user_scope.user_id,
                        RecordRow.person_id.in_(ref_allowed_person_ids),
                        RecordRow.id.in_(dedup_ref_ids),
                        RecordRow.deleted_at.is_(None),
                        RecordRow.review_state != RecordReviewState.HELD.value,
                    )
                )
            ).all()
            ref_by_id = {r.id: r for r in ref_rows}
            if len(ref_by_id) != len(dedup_ref_ids):
                raise NotFoundError("One or more referenced materials do not exist")
            for mid in dedup_ref_ids:
                rec = ref_by_id[mid]
                if person_tiers.get(rec.person_id) is Tier.SILVER:
                    contains_silver_context = True
                pname = person_names.get(rec.person_id, "朋友")
                cat_title, body, clean_snip = _decrypt_global_record(rec, pname)
                decrypted_global_rec_probe[rec.id] = f"{cat_title} {body}"
                happened_str = rec.happened_on.isoformat() if rec.happened_on is not None else None
                record_catalog[rec.id] = CitationRecordMeta(
                    record_id=rec.id,
                    kind=rec.kind,
                    title=cat_title,
                    snippet=clean_snip,
                    happened_on=happened_str,
                    person_id=rec.person_id,
                    person_name=pname,
                )
                enriched_body = _append_surprise_confidentiality_guardrail(
                    _enrich_global_search_cues(_prefix_with_person(pname, body)),
                    extra_probe=cat_title,
                )
                masked_t = mask_hard_pii(cat_title).masked_text
                masked_b = mask_hard_pii(enriched_body).masked_text
                referenced_materials.append(
                    ContextMaterialItem(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=masked_t,
                        body=masked_b,
                        happened_on=happened_str,
                    )
                )
                used_material_chars += len(masked_t) + len(masked_b)

        # 2. Load & rank confirmed facts (+ eligible pending facts STRICTLY for non-Silver contacts!)
        if preload_person_ids:
            global_fact_status_cond = (
                or_(
                    FactRow.status == FactStatus.CONFIRMED.value,
                    and_(
                        FactRow.person_id.in_(non_silver_person_ids),
                        _eligible_pending_fact_clause(user_scope.user_id),
                    ),
                )
                if non_silver_person_ids
                else (FactRow.status == FactStatus.CONFIRMED.value)
            )
            fact_stmt = (
                select(FactRow, RecordRow)
                .outerjoin(
                    RecordRow,
                    and_(
                        FactRow.record_id == RecordRow.id,
                        RecordRow.user_id == user_scope.user_id,
                    ),
                )
                .where(
                    FactRow.user_id == user_scope.user_id,
                    FactRow.person_id.in_(preload_person_ids),
                    global_fact_status_cond,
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
            scored_facts: list[tuple[int, int, BudgetCandidateFact, UUID, RecordRow | None]] = []
            fact_raw_dates: dict[UUID, str | None] = {}
            for idx, (frow, rrow) in enumerate(fact_pairs):
                assert frow.person_id is not None
                pname = person_names.get(frow.person_id, "朋友")
                raw_content = self._cipher.decrypt_str(
                    dek,
                    frow.content_enc,
                    user_id=user_scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=frow.id,
                )
                labeled_content = (
                    f"{PENDING_FACT_CONTEXT_TAG} {raw_content}"
                    if (
                        frow.status == FactStatus.PENDING.value
                        and PENDING_FACT_CONTEXT_TAG not in raw_content
                    )
                    else raw_content
                )
                rec_probe = ""
                if rrow is not None:
                    if rrow.id not in decrypted_global_rec_probe:
                        rt, rb, _rs = _decrypt_global_record(rrow, pname)
                        decrypted_global_rec_probe[rrow.id] = f"{rt} {rb}"
                    rec_probe = decrypted_global_rec_probe.get(rrow.id, "")
                enriched = _append_surprise_confidentiality_guardrail(
                    _enrich_global_search_cues(_prefix_with_person(pname, labeled_content)),
                    extra_probe=rec_probe,
                )
                ftype = FactType(frow.type)
                type_boost = 3 if ftype in (FactType.TABOO, FactType.PROMISE, FactType.DATE) else 0
                rel_score = _score_global_relevance(user_message, enriched) * 10 + type_boost
                fhappened = _format_fact_temporal_anchor(
                    rrow.happened_on if rrow is not None else None,
                    frow.trigger_date,
                )
                fact_raw_dates[frow.id] = (
                    rrow.happened_on.isoformat()
                    if rrow is not None and rrow.happened_on is not None
                    else (frow.trigger_date.isoformat() if frow.trigger_date is not None else None)
                )
                eff_rec_id = rrow.id if rrow is not None else frow.id
                cand = BudgetCandidateFact(
                    fact_id=frow.id,
                    record_id=eff_rec_id,
                    fact_type=ftype,
                    content=enriched,
                    happened_on=fhappened,
                )
                scored_facts.append((rel_score, -idx, cand, frow.person_id, rrow))

            scored_facts.sort(key=lambda item: (item[0], item[1]), reverse=True)
            backing_by_rec: dict[UUID, tuple[UUID, RecordRow]] = {}
            ordered_cands: list[BudgetCandidateFact] = []
            for _sc, _ni, cand, pid, opt_rrow in scored_facts:
                ordered_cands.append(cand)
                if opt_rrow is not None:
                    backing_by_rec[opt_rrow.id] = (pid, opt_rrow)

            # Preserve topical ranking while respecting max_fact_chars budget
            used_fact_chars = 0
            for tf in ordered_cands:
                masked_c = mask_hard_pii(tf.content).masked_text
                if used_fact_chars > 0 and used_fact_chars + len(masked_c) > self._max_fact_chars:
                    continue
                used_fact_chars += len(masked_c)
                confirmed_fact_items.append(
                    ContextFactItem(
                        record_id=tf.record_id,
                        fact_id=tf.fact_id,
                        fact_type=tf.fact_type,
                        content=masked_c,
                        happened_on=tf.happened_on,
                    )
                )
                backing_entry = backing_by_rec.get(tf.record_id)
                if backing_entry is not None and tf.record_id not in record_catalog:
                    b_pid, b_rec = backing_entry
                    b_name = person_names.get(b_pid, "朋友")
                    cat_title, _b_body, clean_snip = _decrypt_global_record(b_rec, b_name)
                    record_catalog[b_rec.id] = CitationRecordMeta(
                        record_id=b_rec.id,
                        kind=b_rec.kind,
                        title=cat_title,
                        snippet=clean_snip,
                        happened_on=(
                            b_rec.happened_on.isoformat()
                            if b_rec.happened_on is not None
                            else fact_raw_dates.get(tf.fact_id)
                        ),
                        person_id=b_pid,
                        person_name=b_name,
                    )

            # 3. Auto-fill topically relevant cross-friend scrapbook materials (including eligible non-Silver pending!)
            has_any_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == user_scope.user_id,
                    FactRow.record_id == RecordRow.id,
                )
            )
            has_active_confirmed_fact = exists(
                select(FactRow.id).where(
                    FactRow.user_id == user_scope.user_id,
                    FactRow.record_id == RecordRow.id,
                    FactRow.status == FactStatus.CONFIRMED.value,
                    FactRow.invalid_at.is_(None),
                )
            )
            global_rec_fact_gate = (
                or_(
                    ~has_any_fact,
                    has_active_confirmed_fact,
                    and_(
                        RecordRow.person_id.in_(non_silver_person_ids),
                        _eligible_pending_record_clause(user_scope.user_id),
                    ),
                )
                if non_silver_person_ids
                else or_(~has_any_fact, has_active_confirmed_fact)
            )
            rec_stmt = select(RecordRow).where(
                RecordRow.user_id == user_scope.user_id,
                RecordRow.person_id.in_(preload_person_ids),
                RecordRow.deleted_at.is_(None),
                RecordRow.review_state != RecordReviewState.HELD.value,
                global_rec_fact_gate,
            )
            if dedup_ref_ids:
                rec_stmt = rec_stmt.where(RecordRow.id.notin_(dedup_ref_ids))

            candidate_recs = (
                await session.scalars(
                    rec_stmt.order_by(
                        RecordRow.is_favorite.desc(),
                        RecordRow.happened_on.desc().nulls_last(),
                        RecordRow.created_at.desc(),
                        RecordRow.id.desc(),
                    ).limit(120)
                )
            ).all()

            scored_recs: list[tuple[int, int, RecordRow, str, str, str]] = []
            for r_idx, rec in enumerate(candidate_recs):
                pname = person_names.get(rec.person_id, "朋友")
                cat_title, full_body, clean_snip = _decrypt_global_record(rec, pname)
                enriched_body = _append_surprise_confidentiality_guardrail(
                    _enrich_global_search_cues(
                        _prefix_with_person(pname, _make_snippet(full_body, max_len=360))
                    ),
                    extra_probe=f"{cat_title} {full_body}",
                )
                r_score = _score_global_relevance(user_message, f"{cat_title} {enriched_body}")
                scored_recs.append((r_score, -r_idx, rec, cat_title, enriched_body, clean_snip))

            scored_recs.sort(key=lambda item: (item[0], item[1]), reverse=True)
            global_mat_limit = max(self._max_auto_materials, 18)
            for _sc, _ni, rec, cat_title, enriched_body, clean_snip in scored_recs[
                :global_mat_limit
            ]:
                pname = person_names.get(rec.person_id, "朋友")
                happened_str = rec.happened_on.isoformat() if rec.happened_on is not None else None
                masked_t = mask_hard_pii(cat_title).masked_text
                masked_b = mask_hard_pii(enriched_body).masked_text
                item_chars = len(masked_t) + len(masked_b)
                if (
                    used_material_chars > 0
                    and used_material_chars + item_chars > self._max_material_chars + 2000
                ):
                    continue
                if rec.id not in record_catalog:
                    record_catalog[rec.id] = CitationRecordMeta(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=cat_title,
                        snippet=clean_snip,
                        happened_on=happened_str,
                        person_id=rec.person_id,
                        person_name=pname,
                    )
                referenced_materials.append(
                    ContextMaterialItem(
                        record_id=rec.id,
                        kind=rec.kind,
                        title=masked_t,
                        body=masked_b,
                        happened_on=happened_str,
                    )
                )
                used_material_chars += item_chars

            # 4. Load upcoming active (+ eligible non-Silver fact-backed proposed) reminders
            global_rem_cond = (
                or_(
                    ReminderRow.status == ReminderStatus.ACTIVE.value,
                    and_(
                        ReminderRow.person_id.in_(non_silver_person_ids),
                        _eligible_proposed_reminder_clause(user_scope.user_id),
                    ),
                )
                if non_silver_person_ids
                else (ReminderRow.status == ReminderStatus.ACTIVE.value)
            )
            rem_rows = (
                await session.scalars(
                    select(ReminderRow)
                    .where(
                        ReminderRow.user_id == user_scope.user_id,
                        ReminderRow.person_id.in_(preload_person_ids),
                        global_rem_cond,
                    )
                    .order_by(
                        ReminderRow.next_fire_at.asc().nulls_last(),
                        ReminderRow.created_at.desc(),
                        ReminderRow.id.desc(),
                    )
                    .limit(16)
                )
            ).all()
            for rem_row in rem_rows:
                raw_rem_t = self._cipher.decrypt_str(
                    dek,
                    rem_row.title_enc,
                    user_id=user_scope.user_id,
                    table="reminders",
                    column="title_enc",
                    row_id=rem_row.id,
                )
                clean_rem_t = sanitize_text(raw_rem_t, allow_empty=True).cleaned_text
                if not clean_rem_t:
                    continue
                if rem_row.status == ReminderStatus.PROPOSED.value:
                    clean_rem_t = f"{PENDING_FACT_CONTEXT_TAG} {clean_rem_t}"
                pname = person_names.get(rem_row.person_id, "朋友")
                sched = _format_reminder_schedule(rem_row, tz_name)
                labeled = _append_surprise_confidentiality_guardrail(
                    f"【{pname}】{clean_rem_t}（{sched}）" if sched else f"【{pname}】{clean_rem_t}"
                )
                if labeled not in active_reminders:
                    active_reminders.append(labeled)
                    prompt_traits.append(f"近期提醒：{mask_hard_pii(labeled).masked_text}")

        # 5. Load global thread rolling summary & recent turns
        thread_row = await session.scalar(
            select(ChatThreadRow).where(
                ChatThreadRow.user_id == user_scope.user_id,
                ChatThreadRow.person_id == global_anchor_id,
            )
        )
        rolling_summary: str | None = None
        if thread_row is not None and thread_row.rolling_summary_enc is not None:
            raw_sum = self._cipher.decrypt_str(
                dek,
                thread_row.rolling_summary_enc,
                user_id=user_scope.user_id,
                table="chat_threads",
                column="rolling_summary_enc",
                row_id=thread_row.id,
            )
            rolling_summary = mask_hard_pii(raw_sum).masked_text

        recent_stmt = select(ChatMessageRow).where(
            ChatMessageRow.user_id == user_scope.user_id,
            ChatMessageRow.person_id == global_anchor_id,
            ChatMessageRow.excluded_from_context.is_(False),
        )
        if exclude_message_id is not None:
            recent_stmt = recent_stmt.where(ChatMessageRow.id != exclude_message_id)

        recent_msg_rows = list(
            (
                await session.scalars(
                    recent_stmt.order_by(
                        ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc()
                    ).limit(self._recent_turn_limit)
                )
            ).all()
        )
        recent_msg_rows.reverse()
        recent_turns = [
            ConversationTurn(
                role=mrow.role,
                content=mask_hard_pii(
                    self._cipher.decrypt_str(
                        dek,
                        mrow.content_enc,
                        user_id=user_scope.user_id,
                        table="chat_messages",
                        column="content_enc",
                        row_id=mrow.id,
                    )
                ).masked_text,
            )
            for mrow in recent_msg_rows
        ]

        chat_input = CompanionChatInput(
            person_id=global_anchor_id,
            person_name="全部好友",
            tier=Tier.CRYSTAL,
            role_tag="全局友圈速览",
            traits=prompt_traits[:40],
            confirmed_facts=confirmed_fact_items,
            referenced_materials=referenced_materials,
            rolling_summary=rolling_summary,
            recent_turns=recent_turns,
            user_message=mask_hard_pii(user_message).masked_text,
            safety_override=safety_override,
            soul_prefs_hint=masked_global_soul_hint,
        )

        masked_global_rems = [mask_hard_pii(r).masked_text for r in active_reminders]
        global_memguard_md = render_memguard_4bucket_markdown(
            person_name="全部好友",
            tier=Tier.CRYSTAL,
            role_tag="全局友圈速览",
            traits=prompt_traits[:40],
            confirmed_facts=confirmed_fact_items,
            referenced_materials=referenced_materials,
            active_reminders=masked_global_rems,
            rolling_summary=rolling_summary,
            peer_card_bullets=(),
            is_global=True,
        )
        global_recent_ctx = "\n".join(f"{t.role}: {t.content}" for t in recent_turns[-4:])
        global_situational_md = select_situational_exemplars(
            chat_input.user_message,
            tier=Tier.CRYSTAL.value,
            recent_context=global_recent_ctx,
            max_entries=2,
        )
        global_director_block, global_thinking_lvl = compile_depth1_turn_director(
            emotional_need="circle_matchmaking",
            tier=Tier.CRYSTAL.value,
            person_name=None,
            has_peer_card=False,
            turn_count=len(recent_turns),
            is_global=True,
            evidence_count=len(record_catalog),
        )
        global_static_sys = build_cupid_static_system_instruction(
            tier=Tier.CRYSTAL.value,
            is_global=True,
        )
        if masked_global_soul_hint:
            global_static_sys = (
                f"{global_static_sys}\n\n# User Soul Preferences\n{masked_global_soul_hint}"
            )

        return BuiltCompanionContext(
            scope=global_scope,
            person_name="全部好友",
            tier=Tier.CRYSTAL,
            person_state=PersonState.ACTIVE,
            role_tag="全局友圈速览",
            traits=prompt_traits[:40],
            chat_input=chat_input,
            allowed_record_ids=frozenset(record_catalog.keys()),
            record_catalog=record_catalog,
            timezone=tz_name,
            late_night_care_enabled=late_night_care_enabled,
            active_reminders=active_reminders,
            is_global=True,
            global_person_aliases=person_aliases,
            global_person_tiers=person_tiers,
            contains_silver_context=contains_silver_context,
            prompt_id="ask_global_circle",
            memguard_markdown=global_memguard_md,
            situational_exemplars=global_situational_md,
            turn_director=global_director_block,
            thinking_level=global_thinking_lvl,
            emotional_need="circle_matchmaking",
            system_instruction=global_static_sys,
            has_peer_card=False,
            soul_prefs_hint=raw_global_soul_hint,
        )
