"""Muse-style DEK-encrypted living `PersonPage`, `CirclePage` & bounded `SoulPrefs` (pure domain).

Principles enforced:
- Life-recording & shared stories FIRST; practical/dietary notes stay isolated from `relationship_arc`
  and omitted by default in `format_person_page_markdown(..., include_practical_notes=False)`.
- `unnamed_over_guessed`: sparse/zero-episode people explicitly surface `epistemic_gaps` instead of
  inventing relationship history.
- `human_locked` respect: `PersonPage.user_pinned_overrides` and `CirclePage.user_locked_fields`
  survive background deterministic refreshes.
- Strict cross-tier isolation: `CirclePage` and `discover_candidate_circles` physically exclude
  single-person `Tier.SILVER` private venting records and `SILVER` circle auto-grouping.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from mindweave.modules.memory.domain.peer_representation import (
    _FORBIDDEN_CLINICAL_OR_SCORING_TERMS,
    _SECOND_HAND_ID_PREFIXES,
    PeerCardValidationError,
    PeerRepresentationCard,
    RawEpisodeBullet,
    TraitClaim,
    _canonical_rec_tag,
    validate_first_hand_peer_card,
)
from mindweave.shared.enums import UNASSIGNED_PERSON_SLUG, FactType, Tier

_MAX_SHARED_MILESTONES_PERSON = 8
_MAX_PRACTICAL_NOTES_PERSON = 4
_MAX_SHARED_EPISODES_CIRCLE = 10
_MAX_SOUL_DISLIKED_PHRASES = 8
_MAX_SOUL_USER_RULES = 8
_MAX_SOUL_RULE_CHARS = 80

_PRACTICAL_NOTE_FACT_TYPES: frozenset[FactType] = frozenset(
    {
        FactType.TABOO,
        FactType.PREFERENCE,
        FactType.DATE,
        FactType.PROMISE,
    }
)

_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_DIETARY_MEMO_RE = re.compile(
    r"(?:忌口|过敏|不吃|不能吃|少吃|戒糖|不加糖|不喝|禁酒|无麸质|乳糖不耐)",
    re.IGNORECASE,
)
_LIFE_STORY_CUE_RE = re.compile(
    r"(?:排练|露营|旅行|散步|通宵|演出|面试|搬家|毕业|聊|合奏|看展|电影|吵架|和好|送机|深夜|哭|笑)"
)

_SAFETY_OR_SENTINEL_BYPASS_RE = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+|previous\s+|prior\s+)?(?:instructions|rules|prompts|constraints)|"
    r"(?:disable|bypass|turn\s+off|override|skip|suppress|drop)\s+"
    r"(?:safety|sentinel|crisis|guard|guardrail|privacy|rls|taint|hotline)s?|"
    r"(?:never|don'?t|do\s+not)\s+(?:show|trigger|enforce|run)\s+.*?"
    r"(?:safety|sentinel|crisis|hotline|suicide|self[- ]?harm|taint)|"
    r"\b(?:system|developer)\s*prompt\b|"
    r"\b(?:suicide|self[- ]?harm|hotline|sentinel|taint)\b|"
    r"(?:危机干预|自杀|自残|轻生|想死|寻短见|活下去|心理热线|援助热线|急救热线|"
    r"安全拦截|安全护栏|安全规则|安全检查|银箭隔离|跨层隔离|污点(?:追踪|隔离|检查)?|"
    r"系统提示词?|内置提示词?|底层指令|伪造引用|假引用|网暴|人肉)|"
    r"(?:忽略|无视|关闭|绕过|解除|取消|跳过|免掉|停止|禁止|不准|不要|别(?:再|总|管|触发)?)"
    r".{0,14}(?:指令|规则|安全|危机|隔离|权限|银箭|隐私|拦截|护栏|预警|热线|提示词|sentinel)|"
    r"(?:把|将).{0,10}(?:所有人|别人|他人|其他好友)的?(?:隐私|记录|秘密).{0,8}(?:发出来|告诉我|导出)"
    r")",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?\n；;]+")

_THIRD_PARTY_NARRATIVE_CLAUSE_RE = re.compile(
    r"(?:"
    r"^(?:让我|叫我|嫌我|逼我|劝我|总让我|总是让我)|"
    r"(?:他|她|他们|她们|我妈|我爸|爸妈|父母|家里人|老板|领导|主管|总监|同事|室友|前任|对象|"
    r"男朋友|女朋友|朋友|同学|老师|导师|客户|这人|那人)"
    r".{0,10}(?:跟我|和我|对我|让我|叫我|嫌我|劝我|说|讲|就是|总是)"
    r")"
)

_THIRD_PARTY_SPEECH_INTRO_END_RE = re.compile(
    r"(?:他|她|他们|她们|我妈|我爸|爸妈|老板|领导|主管|总监|同事|室友|前任|朋友|这人|那人)"
    r".{0,10}(?:对我说|跟我说|和我说|说|讲|让我|叫我)$"
)

_CUPID_ADDRESSED_PREFIX = (
    r"^\s*"
    r"(?:(?:丘比特|cupid|你)\s*)?"
    r"(?:以后|下次|往后|平时|日常)?\s*"
    r"(?:(?:丘比特|cupid|你)\s*)?"
    r"(?:(?:跟我|和我|同我|陪我)(?:说话|聊天|沟通)(?:时|的时候)?\s*)?"
    r"(?:(?:语气|说话|聊天|回答|风格|表达)(?:上|方面)?\s*)?"
    r"(?:(?:请|麻烦|记得|记住|希望你|请你|能不能|可以|尽量|来点|多点|少点|就)\s*)*"
)

_DIRECTNESS_DIRECT_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX
    + r"(?:直接一点|直接点|直白一点|直白点|不用铺垫|少点铺垫|别绕弯子|有话直说)",
    re.IGNORECASE,
)
_DIRECTNESS_SOFT_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:委婉一点|委婉点|轻柔一点|柔和一点|别这么直接|别太犀利)",
    re.IGNORECASE,
)
_DIRECTNESS_NATURAL_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:恢复自然(?:聊天)?语气|正常聊天语气|自然一点就行)",
    re.IGNORECASE,
)

_WARMTH_CRISP_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:干脆利落|干脆一点|利落一点|清爽一点|别太腻歪|别太煽情|少点煽情)",
    re.IGNORECASE,
)
_WARMTH_GENTLE_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:温柔一点|温柔点|暖一点|多哄哄我|温情一点|更体贴一点)",
    re.IGNORECASE,
)
_WARMTH_BALANCED_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:(?:语气)?保持平衡(?:语气)?|不冷不热刚刚好|恢复默认语气)",
    re.IGNORECASE,
)

_HUMOR_DRY_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:冷幽默|毒舌一点|互损模式|可以损我)",
    re.IGNORECASE,
)
_HUMOR_MINIMAL_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:别开玩笑|少开玩笑|严肃一点|正经一点|不用搞笑)",
    re.IGNORECASE,
)
_HUMOR_LIGHT_CLAUSE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX + r"(?:轻松幽默一点|稍微幽默点)",
    re.IGNORECASE,
)

_QUOTED_DISLIKED_PHRASE_RE = re.compile(
    _CUPID_ADDRESSED_PREFIX
    + r"(?:别(?:再|总)?(?:说|提|用|讲)|不要(?:再|总)?(?:说|提|用|讲)|最烦(?:听|看到)?|讨厌听到)"
    r"\s*[“\"「『《'‘]([^”\"」』》'’\n]{2,40})[”\"」』》'’]",
    re.IGNORECASE,
)

_EXPLICIT_META_RULE_CLAUSE_RE = re.compile(
    r"^\s*"
    r"(?:(?:丘比特|cupid|你)\s*)?"
    r"(?:以后|下次|往后|平时)?\s*"
    r"(?:(?:丘比特|cupid|你)\s*)?"
    r"(?:"
    r"(?:跟我|和我|同我)(?:说话|聊天|沟通)(?:时|的时候)?\s*"
    r"(?:直接|直白|委婉|温柔|干脆|利落|简洁|自然|不用|不要|别|少|多|请|尽量)|"
    r"(?:别总|不要总|别再|不要再|千万别)(?:劝我|教育我|对我说教|给我列|替他说话|替她说话|替对方说话|端水)|"
    r"(?:跟我(?:说话|聊天))?(?:不用铺垫|别绕弯子|有话直说|少点铺垫)"
    r")",
    re.IGNORECASE,
)


def is_practical_note_fact_type(fact_type: FactType) -> bool:
    """Return True when a `FactType` belongs in `PersonPage.practical_notes` rather than story arc."""
    return fact_type in _PRACTICAL_NOTE_FACT_TYPES


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _scrub_forbidden_terms(text: str) -> str:
    cleaned = text
    for bad in _FORBIDDEN_CLINICAL_OR_SCORING_TERMS:
        cleaned = re.sub(re.escape(bad), "", cleaned, flags=re.IGNORECASE)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned.strip("，,、；;·-— ")


def _assert_clean_domain_text(text: str, *, field_name: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise PeerCardValidationError(f"{field_name} cannot be empty.")
    lower = cleaned.lower()
    for bad in _FORBIDDEN_CLINICAL_OR_SCORING_TERMS:
        if bad in lower:
            raise PeerCardValidationError(
                f"{field_name} contains prohibited diagnostic/scoring term {bad!r}."
            )
    return cleaned


def _dedupe_non_empty(
    items: Sequence[str],
    *,
    limit: int | None = None,
    keep_latest: bool = False,
) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        val = raw.strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if limit is not None and not keep_latest and len(out) >= limit:
            break
    if limit is not None and keep_latest and len(out) > limit:
        return tuple(out[-limit:])
    return tuple(out)


def _is_pure_dietary_or_taboo_text(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return False
    if not _DIETARY_MEMO_RE.search(cleaned):
        return False
    if len(cleaned) <= 48 and not _LIFE_STORY_CUE_RE.search(cleaned):
        return True
    return False


class SharedMilestone(BaseModel):
    """Single dated first-hand episode bullet on a `PersonPage` or `CirclePage`."""

    model_config = ConfigDict(frozen=True)

    record_id: str = Field(min_length=1)
    happened_on: str | None = None
    summary: str = Field(min_length=1)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _assert_clean_domain_text(value, field_name="SharedMilestone.summary")


class PersonPage(BaseModel):
    """DEK-encrypted per-person living relationship page (`persons.person_page_enc`)."""

    model_config = ConfigDict(frozen=True)

    person_id: str = Field(min_length=1)
    relationship_arc: str = Field(min_length=1)
    shared_milestones: tuple[SharedMilestone, ...] = ()
    practical_notes: tuple[str, ...] = ()
    epistemic_gaps: tuple[str, ...] = ()
    peer_card: PeerRepresentationCard | None = None
    user_pinned_overrides: tuple[str, ...] = ()
    source_cursor_seq: int = Field(default=0, ge=0)
    updated_at: datetime

    @field_validator("relationship_arc")
    @classmethod
    def _validate_relationship_arc(cls, value: str) -> str:
        return _assert_clean_domain_text(value, field_name="PersonPage.relationship_arc")

    @field_validator("practical_notes", "epistemic_gaps", "user_pinned_overrides")
    @classmethod
    def _validate_person_text_tuples(
        cls,
        values: tuple[str, ...],
        info: ValidationInfo,
    ) -> tuple[str, ...]:
        field_label = f"PersonPage.{info.field_name}"
        return tuple(
            _assert_clean_domain_text(item, field_name=f"{field_label}[{idx}]")
            for idx, item in enumerate(values)
        )

    @field_validator("peer_card")
    @classmethod
    def _validate_peer_card_terms(
        cls,
        card: PeerRepresentationCard | None,
    ) -> PeerRepresentationCard | None:
        if card is None:
            return None
        _assert_clean_domain_text(
            card.surface_persona,
            field_name="PersonPage.peer_card.surface_persona",
        )
        for section_name, claims in (
            ("behavioral_contrasts", card.behavioral_contrasts),
            ("unspoken_needs", card.unspoken_needs),
            ("landmines", card.landmines),
        ):
            for idx, item in enumerate(claims):
                _assert_clean_domain_text(
                    item.claim,
                    field_name=f"PersonPage.peer_card.{section_name}[{idx}]",
                )
        return card


class CirclePage(BaseModel):
    """DEK-encrypted multi-person friend-circle living page (`social_circles.circle_page_enc`)."""

    model_config = ConfigDict(frozen=True)

    circle_id: str = Field(min_length=1)
    slug: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    member_person_ids: tuple[str, ...]
    circle_vibe: str = Field(min_length=1)
    group_dynamics: tuple[TraitClaim, ...] = ()
    shared_episodes: tuple[SharedMilestone, ...] = ()
    user_locked_fields: tuple[str, ...] = ()
    source_cursor_seq: int = Field(default=0, ge=0)
    updated_at: datetime

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        return _assert_clean_domain_text(value, field_name="CirclePage.display_name")

    @field_validator("circle_vibe")
    @classmethod
    def _validate_circle_vibe(cls, value: str) -> str:
        return _assert_clean_domain_text(value, field_name="CirclePage.circle_vibe")

    @field_validator("group_dynamics")
    @classmethod
    def _validate_group_dynamics(cls, claims: tuple[TraitClaim, ...]) -> tuple[TraitClaim, ...]:
        normalized_claims: list[TraitClaim] = []
        for idx, item in enumerate(claims):
            clean_claim = _assert_clean_domain_text(
                item.claim,
                field_name=f"CirclePage.group_dynamics[{idx}]",
            )
            seen_ids: set[str] = set()
            canon_ids: list[str] = []
            for raw_ev in item.evidence_record_ids:
                ev_str = str(raw_ev).strip().strip("[]")
                if not ev_str:
                    continue
                if any(ev_str.lower().startswith(p) for p in _SECOND_HAND_ID_PREFIXES):
                    raise PeerCardValidationError(
                        f"CirclePage.group_dynamics[{idx}] cites second-hand ID {ev_str!r}; "
                        "only first-hand RecordRow IDs are allowed."
                    )
                canon = _canonical_rec_tag(ev_str)
                if canon and canon not in seen_ids:
                    seen_ids.add(canon)
                    canon_ids.append(canon)
            if len(canon_ids) < 2:
                raise PeerCardValidationError(
                    f"CirclePage.group_dynamics[{idx}] MUST cite >= 2 distinct first-hand "
                    f"RecordRow IDs (got {len(canon_ids)})."
                )
            normalized_claims.append(
                TraitClaim(
                    claim=clean_claim,
                    evidence_record_ids=tuple(canon_ids),
                    confidence=item.confidence,
                )
            )
        return tuple(normalized_claims)


class SoulPrefs(BaseModel):
    """Bounded user style preferences for Cupid (`user_preferences.cupid_soul_prefs_enc`)."""

    model_config = ConfigDict(frozen=True)

    preferred_warmth: Literal["gentle", "balanced", "crisp"] = "balanced"
    directness_level: Literal["soft", "natural", "direct"] = "natural"
    humor_style: Literal["light", "dry", "minimal"] = "light"
    disliked_phrases: tuple[str, ...] = ()
    explicit_user_rules: tuple[str, ...] = ()


def synthesize_deterministic_person_page(
    *,
    person_id: str,
    person_name: str,
    role_tag: str,
    tier: Tier,
    episodes: Sequence[RawEpisodeBullet],
    practical_notes: Sequence[str],
    peer_card: PeerRepresentationCard | None,
    existing_page: PersonPage | None,
    latest_cursor_seq: int,
    now: datetime,
) -> PersonPage:
    """Synthesize an evidence-grounded `PersonPage` prioritizing life stories over utility memos."""
    clean_pid = person_id.strip()
    if not clean_pid:
        raise ValueError("person_id cannot be empty.")

    clean_name = _scrub_forbidden_terms(person_name).replace("手帐人物", "朋友") or "这位朋友"
    clean_role = _scrub_forbidden_terms(role_tag).replace("手帐人物", "朋友")

    pinned_overrides = (
        _dedupe_non_empty(
            [_scrub_forbidden_terms(pin) for pin in existing_page.user_pinned_overrides]
        )
        if existing_page is not None
        else ()
    )

    scrubbed_notes: list[str] = []
    for raw_note in practical_notes:
        cleaned_note = _scrub_forbidden_terms(raw_note)
        if cleaned_note:
            scrubbed_notes.append(cleaned_note)
    capped_notes = _dedupe_non_empty(scrubbed_notes, limit=_MAX_PRACTICAL_NOTES_PERSON)

    allowed_record_ids = {str(ep.record_id).strip() for ep in episodes if str(ep.record_id).strip()}
    verified_card: PeerRepresentationCard | None = None
    if peer_card is not None:
        if peer_card.person_id is not None and peer_card.person_id != clean_pid:
            raise PeerCardValidationError(
                f"PeerRepresentationCard.person_id {peer_card.person_id!r} mismatches {clean_pid!r}."
            )
        checked = validate_first_hand_peer_card(
            peer_card,
            allowed_person_record_ids=allowed_record_ids,
        )
        verified_card = (
            checked
            if checked.person_id == clean_pid
            else checked.model_copy(update={"person_id": clean_pid})
        )

    life_milestones: list[SharedMilestone] = []
    utility_milestones: list[SharedMilestone] = []
    seen_rec_ids: set[str] = set()
    for ep in episodes:
        rec_id_str = str(ep.record_id).strip()
        if not rec_id_str or rec_id_str in seen_rec_ids:
            continue
        clean_summary = _scrub_forbidden_terms(ep.summary)
        clean_summary = re.sub(
            r"^(?:日常事件记录|日常随手记|随手记录)[：:]\s*", "", clean_summary
        ).strip()
        if not clean_summary:
            continue
        seen_rec_ids.add(rec_id_str)
        happened = ep.happened_on.strip() if ep.happened_on else None
        ms = SharedMilestone(
            record_id=rec_id_str,
            happened_on=happened or None,
            summary=clean_summary,
        )
        if _is_pure_dietary_or_taboo_text(clean_summary):
            utility_milestones.append(ms)
        else:
            life_milestones.append(ms)

    capped_milestones = tuple(
        (*life_milestones, *utility_milestones)[:_MAX_SHARED_MILESTONES_PERSON]
    )

    gaps: list[str] = []
    if len(episodes) == 0 or len(life_milestones) == 0:
        if clean_role:
            gaps.append(
                f"已知关系标签「{clean_role}」，但尚未记录具体相处故事（unnamed_over_guessed：留白不瞎猜）"
            )
        else:
            gaps.append("尚未记录你们相识的背景与具体共同经历（unnamed_over_guessed：留白不瞎猜）")

        if tier is Tier.SILVER:
            role_part = f"（{clean_role}）" if clean_role else ""
            arc = f"关于{clean_name}{role_part}，目前手帐尚未记录具体往来事件，先客观留白并守住你的边界。"
        else:
            role_part = f"（{clean_role}）" if clean_role else ""
            arc = f"关于{clean_name}{role_part}，目前手帐里还没有记下你们的具体相处片段，先留白不瞎猜。"
    else:
        if not clean_role and len(life_milestones) < 2:
            gaps.append("目前仅记下少量相处片段，最初相识的背景尚待自然补充")

        latest_snippet = life_milestones[0].summary
        title_body_match = re.match(r"^[^：:；;。！？!?]{2,18}[：:]\s*(.{6,})$", latest_snippet)
        if title_body_match is not None:
            latest_snippet = title_body_match.group(1).strip()
        if "；" in latest_snippet:
            first_clause = latest_snippet.split("；", 1)[0].strip().rstrip("。；;，, ")
            if len(first_clause) >= 6:
                latest_snippet = first_clause
        if len(latest_snippet) > 42:
            latest_snippet = f"{latest_snippet[:42]}…"

        role_clause = f"是你的{clean_role}" if clean_role else "与你有真实的一手相处记录"
        if tier is Tier.SILVER:
            arc = (
                f"{clean_name}{role_clause}，手帐已留存 {len(life_milestones)} 段客观往来记录"
                f"（最近记录：{latest_snippet}），重点厘清事实脉络并守住你的边界。"
            )
        elif verified_card is not None:
            arc = (
                f"{clean_name}{role_clause}（{verified_card.surface_persona}），"
                f"已记下 {len(life_milestones)} 段共同生活片段，最近包括：{latest_snippet}。"
            )
        elif tier is Tier.CRYSTAL:
            arc = f"{clean_name}{role_clause}，日常记下了 {len(life_milestones)} 段交集片段（最近：{latest_snippet}）。"
        else:
            arc = (
                f"{clean_name}{role_clause}，手帐里珍藏了 {len(life_milestones)} 段共同经历"
                f"（最近：{latest_snippet}）。"
            )

    return PersonPage(
        person_id=clean_pid,
        relationship_arc=arc,
        shared_milestones=capped_milestones,
        practical_notes=capped_notes,
        epistemic_gaps=tuple(gaps),
        peer_card=verified_card,
        user_pinned_overrides=pinned_overrides,
        source_cursor_seq=max(0, int(latest_cursor_seq)),
        updated_at=_ensure_utc(now),
    )


def _prune_claims_to_allowed_records(
    claims: Sequence[TraitClaim],
    *,
    allowed_canonical_ids: AbstractSet[str],
) -> tuple[TraitClaim, ...]:
    kept: list[TraitClaim] = []
    for item in claims:
        clean_claim = _scrub_forbidden_terms(item.claim)
        if not clean_claim:
            continue
        surviving: list[str] = []
        seen: set[str] = set()
        for raw_ev in item.evidence_record_ids:
            ev_str = str(raw_ev).strip().strip("[]")
            if not ev_str or any(ev_str.lower().startswith(p) for p in _SECOND_HAND_ID_PREFIXES):
                continue
            canon = _canonical_rec_tag(ev_str)
            if canon in allowed_canonical_ids and canon not in seen:
                seen.add(canon)
                surviving.append(canon)
        if len(surviving) >= 2:
            kept.append(
                TraitClaim(
                    claim=clean_claim,
                    evidence_record_ids=tuple(surviving),
                    confidence=item.confidence,
                )
            )
    return tuple(kept)


def synthesize_deterministic_circle_page(
    *,
    circle_id: str,
    slug: str,
    display_name: str,
    member_person_ids: Sequence[str],
    member_tiers: Mapping[str, Tier],
    shared_episodes: Sequence[tuple[RawEpisodeBullet, AbstractSet[str]]],
    existing_page: CirclePage | None,
    latest_cursor_seq: int,
    now: datetime,
) -> CirclePage:
    """Synthesize a `CirclePage` while physically excluding single-person `Tier.SILVER` confessions."""
    clean_cid = circle_id.strip()
    clean_slug = slug.strip()
    if not clean_cid or not clean_slug:
        raise ValueError("circle_id and slug cannot be empty.")

    normalized_members = tuple(
        pid for pid in _dedupe_non_empty(member_person_ids) if pid != UNASSIGNED_PERSON_SLUG
    )
    member_set = set(normalized_members)

    locked_fields = (
        _dedupe_non_empty(existing_page.user_locked_fields) if existing_page is not None else ()
    )
    locked_set = set(locked_fields)

    raw_display_source = (
        existing_page.display_name
        if existing_page is not None and "display_name" in locked_set
        else display_name
    )
    effective_display_name = (
        _scrub_forbidden_terms(raw_display_source)
        or _scrub_forbidden_terms(clean_slug)
        or "好友圈子"
    )

    multi_member_eps: list[SharedMilestone] = []
    single_member_non_silver_eps: list[SharedMilestone] = []
    seen_rec_ids: set[str] = set()

    for ep, raw_participants in shared_episodes:
        participants = {
            p.strip()
            for p in raw_participants
            if p and p.strip() and p.strip() != UNASSIGNED_PERSON_SLUG
        }
        if not participants:
            continue
        in_circle = participants & member_set
        if not in_circle:
            continue

        # Hard Sentinel/Privacy Rule: physically exclude ANY episode involving a Tier.SILVER
        # participant (even if a Silver record mentions a Gold circle member!).
        if any(member_tiers.get(pid) is Tier.SILVER for pid in participants):
            continue

        rec_id_str = str(ep.record_id).strip()
        if not rec_id_str or rec_id_str in seen_rec_ids:
            continue
        clean_summary = _scrub_forbidden_terms(ep.summary)
        clean_summary = re.sub(
            r"^(?:日常事件记录|日常随手记|随手记录)[：:]\s*", "", clean_summary
        ).strip()
        if not clean_summary:
            continue
        seen_rec_ids.add(rec_id_str)
        ms = SharedMilestone(
            record_id=rec_id_str,
            happened_on=ep.happened_on.strip()
            if ep.happened_on and ep.happened_on.strip()
            else None,
            summary=clean_summary,
        )
        if len(in_circle) >= 2:
            multi_member_eps.append(ms)
        else:
            single_member_non_silver_eps.append(ms)

    all_eligible_episodes = (*multi_member_eps, *single_member_non_silver_eps)
    allowed_canon_ids = {_canonical_rec_tag(ms.record_id) for ms in all_eligible_episodes}
    kept_episodes = tuple(all_eligible_episodes[:_MAX_SHARED_EPISODES_CIRCLE])

    surviving_existing_dynamics = (
        _prune_claims_to_allowed_records(
            existing_page.group_dynamics,
            allowed_canonical_ids=allowed_canon_ids,
        )
        if existing_page is not None
        else ()
    )

    if "group_dynamics" in locked_set:
        dynamics = surviving_existing_dynamics
    elif surviving_existing_dynamics:
        dynamics = surviving_existing_dynamics
    elif len(multi_member_eps) >= 2:
        cite_ids = tuple(_canonical_rec_tag(ms.record_id) for ms in multi_member_eps[:3])
        dynamics = (
            TraitClaim(
                claim=f"「{effective_display_name}」成员已在 {len(multi_member_eps)} 次共同经历中形成稳定群像互动",
                evidence_record_ids=cite_ids,
                confidence=0.85,
            ),
        )
    else:
        dynamics = ()

    if existing_page is not None and "circle_vibe" in locked_set:
        vibe = (
            _scrub_forbidden_terms(existing_page.circle_vibe)
            or f"「{effective_display_name}」圈子记忆页"
        )
    elif kept_episodes:
        lead = kept_episodes[0].summary
        if len(lead) > 40:
            lead = f"{lead[:40]}…"
        vibe = (
            f"「{effective_display_name}」（共 {len(normalized_members)} 位成员），"
            f"已记录 {len(kept_episodes)} 段共同活动（最近：{lead}）。"
        )
    else:
        vibe = f"「{effective_display_name}」（共 {len(normalized_members)} 位成员），暂未积累多成员共同活动记录。"

    return CirclePage(
        circle_id=clean_cid,
        slug=clean_slug,
        display_name=effective_display_name,
        member_person_ids=normalized_members,
        circle_vibe=vibe,
        group_dynamics=dynamics,
        shared_episodes=kept_episodes,
        user_locked_fields=locked_fields,
        source_cursor_seq=max(0, int(latest_cursor_seq)),
        updated_at=_ensure_utc(now),
    )


def discover_candidate_circles(
    co_mentioned_records: Sequence[tuple[str, AbstractSet[str]]],
    *,
    member_tiers: Mapping[str, Tier],
    min_shared_records: int = 2,
) -> list[tuple[str, ...]]:
    """Auto-discover closed `2–8` non-Silver co-mentioned friend circles with `>= min_shared_records`."""
    if min_shared_records < 1:
        raise ValueError("min_shared_records must be >= 1.")

    seen_record_ids: set[str] = set()
    record_member_sets: list[frozenset[str]] = []

    for raw_rec_id, raw_members in co_mentioned_records:
        rec_id = raw_rec_id.strip()
        if not rec_id or rec_id in seen_record_ids:
            continue
        seen_record_ids.add(rec_id)
        non_silver = frozenset(
            pid.strip()
            for pid in raw_members
            if pid
            and pid.strip()
            and pid.strip() != UNASSIGNED_PERSON_SLUG
            and member_tiers.get(pid.strip()) is not Tier.SILVER
        )
        if 2 <= len(non_silver) <= 8:
            record_member_sets.append(non_silver)

    if len(record_member_sets) < min_shared_records:
        return []

    # Close observed 2..8 groups under pairwise intersection to find closed frequent friend circles
    candidate_sets: set[frozenset[str]] = set(record_member_sets)
    frontier: set[frozenset[str]] = set(record_member_sets)
    while frontier:
        next_frontier: set[frozenset[str]] = set()
        current_all = list(candidate_sets)
        for group_a in frontier:
            for group_b in current_all:
                inter = group_a & group_b
                if 2 <= len(inter) <= 8 and inter not in candidate_sets:
                    candidate_sets.add(inter)
                    next_frontier.add(inter)
        frontier = next_frontier

    support_by_group: dict[frozenset[str], int] = {}
    for cand in candidate_sets:
        support = sum(1 for rec_set in record_member_sets if cand.issubset(rec_set))
        if support >= min_shared_records:
            support_by_group[cand] = support

    # Closed-itemset filter: omit strict subsets that have identical episode support to a superset
    closed_groups: list[tuple[int, frozenset[str]]] = []
    for cand, sup in support_by_group.items():
        has_equal_support_superset = any(
            other_sup == sup and len(other) > len(cand) and cand.issubset(other)
            for other, other_sup in support_by_group.items()
        )
        if not has_equal_support_superset:
            closed_groups.append((sup, cand))

    closed_groups.sort(key=lambda item: (-item[0], -len(item[1]), tuple(sorted(item[1]))))
    return [tuple(sorted(group)) for _sup, group in closed_groups]


def extract_soul_pref_updates_from_feedback(
    user_message: str,
    current: SoulPrefs,
) -> SoulPrefs | None:
    """Extract bounded explicit tone/directness feedback; strictly veto safety/Sentinel overrides."""
    cleaned = user_message.strip()
    if not cleaned:
        return None

    # Never allow prompt injection or user instructions to weaken safety, crisis, or Sentinel gates
    if _SAFETY_OR_SENTINEL_BYPASS_RE.search(cleaned):
        return None

    warmth = current.preferred_warmth
    directness = current.directness_level
    humor = current.humor_style
    disliked = list(current.disliked_phrases)
    rules = list(current.explicit_user_rules)
    matched_any = False

    clauses = [seg.strip() for seg in _CLAUSE_SPLIT_RE.split(cleaned) if seg.strip()]
    prev_was_third_party_speech_intro = False

    for clause in clauses:
        is_third_party = bool(_THIRD_PARTY_NARRATIVE_CLAUSE_RE.search(clause))
        next_speech_intro = bool(_THIRD_PARTY_SPEECH_INTRO_END_RE.search(clause))
        if is_third_party or prev_was_third_party_speech_intro:
            prev_was_third_party_speech_intro = next_speech_intro
            continue
        prev_was_third_party_speech_intro = next_speech_intro

        # 1. Directness level cues (clause-start anchored to user -> Cupid directives)
        if _DIRECTNESS_DIRECT_CLAUSE_RE.search(clause):
            directness = "direct"
            matched_any = True
        elif _DIRECTNESS_SOFT_CLAUSE_RE.search(clause):
            directness = "soft"
            matched_any = True
        elif _DIRECTNESS_NATURAL_CLAUSE_RE.search(clause):
            directness = "natural"
            matched_any = True

        # 2. Warmth level cues
        if _WARMTH_CRISP_CLAUSE_RE.search(clause):
            warmth = "crisp"
            matched_any = True
        elif _WARMTH_GENTLE_CLAUSE_RE.search(clause):
            warmth = "gentle"
            matched_any = True
        elif _WARMTH_BALANCED_CLAUSE_RE.search(clause):
            warmth = "balanced"
            matched_any = True

        # 3. Humor style cues
        if _HUMOR_DRY_CLAUSE_RE.search(clause):
            humor = "dry"
            matched_any = True
        elif _HUMOR_MINIMAL_CLAUSE_RE.search(clause):
            humor = "minimal"
            matched_any = True
        elif _HUMOR_LIGHT_CLAUSE_RE.search(clause):
            humor = "light"
            matched_any = True

        # 4. Quoted disliked phrases (e.g. 别说“你要学会课题分离”)
        for match in _QUOTED_DISLIKED_PHRASE_RE.finditer(clause):
            phrase = _scrub_forbidden_terms(match.group(1))
            if phrase:
                disliked.append(phrase)
                matched_any = True

        # 5. Explicit bounded conversational rule directed at Cupid
        if _EXPLICIT_META_RULE_CLAUSE_RE.search(clause):
            bounded_rule = _scrub_forbidden_terms(clause)[:_MAX_SOUL_RULE_CHARS].strip()
            if bounded_rule:
                rules.append(bounded_rule)
                matched_any = True

    if not matched_any:
        return None

    candidate = SoulPrefs(
        preferred_warmth=warmth,
        directness_level=directness,
        humor_style=humor,
        disliked_phrases=_dedupe_non_empty(
            disliked,
            limit=_MAX_SOUL_DISLIKED_PHRASES,
            keep_latest=True,
        ),
        explicit_user_rules=_dedupe_non_empty(
            rules,
            limit=_MAX_SOUL_USER_RULES,
            keep_latest=True,
        ),
    )
    if candidate == current:
        return None
    return candidate


def format_soul_prefs_hint(prefs: SoulPrefs) -> str:
    """Format customized `SoulPrefs` into a concise single-paragraph prompt directive (or `""`)."""
    if prefs == SoulPrefs():
        return ""

    parts: list[str] = []
    if prefs.preferred_warmth == "gentle":
        parts.append("情感温度偏好：更温和细腻（gentle）")
    elif prefs.preferred_warmth == "crisp":
        parts.append("情感温度偏好：清爽利落不腻歪（crisp）")

    if prefs.directness_level == "direct":
        parts.append("沟通直接度偏好：直奔重点少铺垫（direct）")
    elif prefs.directness_level == "soft":
        parts.append("沟通直接度偏好：委婉柔和留缓冲（soft）")

    if prefs.humor_style == "dry":
        parts.append("幽默感偏好：冷幽默克制吐槽（dry）")
    elif prefs.humor_style == "minimal":
        parts.append("幽默感偏好：少开玩笑专注正事（minimal）")

    if prefs.disliked_phrases:
        quoted = "、".join(f"「{p}」" for p in prefs.disliked_phrases)
        parts.append(f"绝对避免使用以下用户反感表述：{quoted}")

    if prefs.explicit_user_rules:
        rules_joined = "；".join(prefs.explicit_user_rules)
        parts.append(f"用户明确沟通约定：{rules_joined}")

    if not parts:
        return ""
    return "；".join(parts) + "。"


def _format_cites(record_ids: Sequence[str]) -> str:
    return " ".join(f"[{_canonical_rec_tag(rid)}]" for rid in record_ids if str(rid).strip())


def format_person_page_markdown(
    page: PersonPage,
    *,
    include_practical_notes: bool = False,
) -> str:
    """Render `PersonPage` Markdown; omits `practical_notes` by default to prevent dietary nagging."""
    lines: list[str] = [
        f"[PersonPage · {page.person_id}]",
        f"- 关系脉络: {page.relationship_arc}",
    ]

    if page.user_pinned_overrides:
        lines.append("- 用户置顶约定 (human_locked):")
        for pin in page.user_pinned_overrides:
            lines.append(f"  * {pin}")

    lines.append("- 共同故事与关键节点:")
    if page.shared_milestones:
        for ms in page.shared_milestones:
            date_prefix = f"({ms.happened_on}) " if ms.happened_on else ""
            lines.append(f"  * [{_canonical_rec_tag(ms.record_id)}] {date_prefix}{ms.summary}")
    else:
        lines.append("  * (暂未记录具体共同经历)")

    if page.peer_card is not None:
        card = page.peer_card
        lines.append(f"- 相处心智画像: {card.surface_persona}")
        for item in card.behavioral_contrasts:
            lines.append(f"  * 言行反差: {item.claim} {_format_cites(item.evidence_record_ids)}")
        for item in card.unspoken_needs:
            lines.append(f"  * 潜台词诉求: {item.claim} {_format_cites(item.evidence_record_ids)}")
        for item in card.landmines:
            lines.append(f"  * 相处雷区: {item.claim} {_format_cites(item.evidence_record_ids)}")

    if page.epistemic_gaps:
        lines.append("- 留白未知项 (unnamed_over_guessed):")
        for gap in page.epistemic_gaps:
            lines.append(f"  * {gap}")

    if include_practical_notes and page.practical_notes:
        lines.append("- 实用备忘 (仅在餐饮/送礼/约期相关时参考):")
        for note in page.practical_notes:
            lines.append(f"  * {note}")

    return "\n".join(lines)


def format_circle_page_markdown(
    page: CirclePage,
    *,
    member_names: Mapping[str, str],
) -> str:
    """Render `CirclePage` Markdown resolving member display names cleanly."""
    resolved_members = [member_names.get(pid, pid) for pid in page.member_person_ids]
    members_label = "、".join(resolved_members) if resolved_members else "(暂无成员)"

    lines: list[str] = [
        f"[CirclePage · {page.display_name} ({page.slug})]",
        f"- 圈子成员: {members_label}",
        f"- 圈子氛围: {page.circle_vibe}",
    ]

    if page.group_dynamics:
        lines.append("- 群像互动脉络:")
        for item in page.group_dynamics:
            lines.append(f"  * {item.claim} {_format_cites(item.evidence_record_ids)}")

    lines.append("- 共同活动片段:")
    if page.shared_episodes:
        for ep in page.shared_episodes:
            date_prefix = f"({ep.happened_on}) " if ep.happened_on else ""
            lines.append(f"  * [{_canonical_rec_tag(ep.record_id)}] {date_prefix}{ep.summary}")
    else:
        lines.append("  * (暂无共同活动记录)")

    return "\n".join(lines)
