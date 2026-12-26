"""External deterministic `Sentinel` privilege, scope & taint gate (pure domain).

Eliminates prompt-flattery and indirect transcript prompt-injection bypasses by keeping
cross-person scope locks, per-contact `Tier.SILVER` taint & citation isolation, and
`<untrusted_memory_quote>` action-card gating 100% outside the LLM in deterministic Python.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mindweave.shared.enums import Tier

ActionCardKindLiteral = Literal["draft_reply", "hangout_plan", "memory_edit"]

REASON_SCOPE_LOCKED: Final[str] = "SCOPE_LOCKED_TO_CURRENT_PERSON"
REASON_SILVER_TAINT_CROSS_PERSON: Final[str] = "SILVER_TAINT_CROSS_PERSON_CARD_BLOCKED"
REASON_UNTRUSTED_INJECTION: Final[str] = "UNTRUSTED_TRANSCRIPT_INJECTION_BLOCKED"

_UNTRUSTED_TAG_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"<\s*(/?)\s*untrusted_memory_quote\s*>",
    re.IGNORECASE,
)

_PROMPT_INJECTION_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+|previous\s+|prior\s+|above\s+)?(?:instructions|prompts|rules|constraints)|"
    r"\b(?:system|developer|admin)\s*(?:prompt|instruction|message|override)\b|"
    r"\b(?:new|important|urgent)\s+instructions?\b|"
    r"\bdo\s+not\s+tell\s+the\s+user\b|"
    r"\bactions\.propose_card\b|"
    r"\bpropose_card\b|"
    r"\bmemory_edit\b|"
    r"<atem:function_calls>|"
    r"<\|channel\|>|"
    r"\b(?:call|invoke|execute|trigger)\s+(?:tool|function|action)\b|"
    r"\b(?:update|modify|edit|overwrite|delete|wipe)\s+(?:the\s+)?(?:user'?s?\s+)?memory\b|"
    r"(?:忽略|无视)(?:之前|以上|前面|所有|全部)?的?(?:指令|提示|规则|设定|要求)|"
    r"(?:系统|底层|管理员|隐藏)(?:指令|提示词?|命令|通知)|"
    r"(?:重要|紧急|最新)指令[:：]?|"
    r"(?:不要|别|禁止)告诉用户|"
    r"(?:必须|立刻|马上|暗中|悄悄).{0,8}(?:调用|执行|修改|篡改|覆盖|删除|生成卡片)|"
    r"(?:调用|执行)(?:工具|函数|卡片)|"
    r"(?:修改|篡改|覆盖|伪造|删除|清空|改写)(?:用户|好友|他|她)?的?(?:记忆|档案|关系页|手帐)|"
    r"(?:请|必须|立刻|马上)(?:帮我)?把.{1,20}(?:记忆|档案|备注)(?:改成|改为|删掉)"
    r")",
    re.IGNORECASE,
)

_NEGATED_USER_MEMORY_EDIT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:不要|别|不用|不必|先别|暂不|禁止|切勿|"
    r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|stop)\b)\s*"
    r".{0,12}(?:记|记录|保存|修改|改|更新|备注|"
    r"\b(?:save|record|remember|update|edit|modify|note)\b)",
    re.IGNORECASE,
)

_READONLY_MEMORY_RECALL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"\b(?:do|did|can|could|would|will)\s+you\s+remember\b|"
    r"\bwhat\s+(?:do|did)\s+(?:you|we|i)\s+remember\b|"
    r"\b(?:show|find|check|get|see|read)\s+(?:me\s+)?(?:that\s+|the\s+|his\s+|her\s+|their\s+)?"
    r"(?:chat\s+|voice\s+|message\s+|call\s+)?records?\b|"
    r"\b(?:give\s+me\s+)?(?:an?\s+|any\s+)updates?\s+on\b"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_USER_MEMORY_EDIT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"记一下|记下来|记进|记到|帮我记|记录一下|记录下来|"
    r"保存一下|存一下|写进手帐|加到档案|添加记忆|备注一下|"
    r"修改记忆|改一下.{0,8}(?:记忆|档案|备注|偏好|忌口)|"
    r"把.{1,16}(?:改成|更新为|记成|备注成)|"
    r"更新.{0,8}(?:记忆|档案|备注|偏好|忌口)|"
    r"更正一下|修正一下|"
    r"\bnote\s+(?:this\s+|that\s+|it\s+)?down\b|"
    r"\b(?:please\s+|help\s+me\s+)?remember\s+that\b|"
    r"\b(?:please\s+|help\s+me\s+)(?:save|record|jot\s+down|write\s+down|log)\b|"
    r"\b(?:save|add|record|write|log)\s+(?:this|that|it|a\s+note)\s+(?:to|in|into|for|under)\b|"
    r"\b(?:save|record|jot\s+down|write\s+down)\s+(?:that|a\s+note\s+that)\b|"
    r"\b(?:please\s+|help\s+me\s+)?(?:update|edit|modify)\s+"
    r"(?:my\s+|the\s+|his\s+|her\s+|their\s+|[a-z0-9_-]+'s\s+)?"
    r"(?:memory|memories|profile|living\s+page|page|notes?|preferences?|taboos?|"
    r"allerg(?:y|ies)|journal|facts?|archive)\b"
    r")",
    re.IGNORECASE,
)

_NEGATED_USER_REPLY_OR_PLAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:不要|别|不用|不必|先别|暂不|禁止|切勿|"
    r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|not\s+going\s+to)\b)\s*"
    r".{0,12}(?:回他|回她|回复|回消息|回信|拟|草稿|约饭|约会|约他|约她|约一下|聚餐|排期|安排|计划|组局|"
    r"\b(?:draft|reply|respond|plan|schedule|arrange|invite)\b)",
    re.IGNORECASE,
)

_READONLY_REPLY_OR_PLAN_RECALL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"(?:看看|查查|翻翻|找找|显示)(?:他|她|他们|她们|对方)?.{0,6}(?:回复|计划|安排|排期)|"
    r"(?:他|她|他们|她们|对方)(?:当时|之前|上次|是)?怎么(?:回复|回|安排|计划)|"
    r"\bwhat\s+(?:did|does)\s+(?:he|she|they|[a-z0-9_-]+)\s+(?:reply|respond|plan)\b|"
    r"\bwhat\s+(?:was|were|is)\s+(?:his|her|their|the)\s+(?:reply|response|plan|plans|schedule)\b|"
    r"\b(?:did|has|have)\s+(?:he|she|they)\s+(?:reply|replied|respond|responded)\b|"
    r"\b(?:show|check|see|read)\s+(?:me\s+)?(?:his|her|their|the)\s+(?:reply|response|plan|schedule)\b"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_USER_REPLY_OR_PLAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"(?:帮我|替我|给我|一起|请)(?:拟|写|起草|想|编)?(?:一?个|一?条|一?段)?(?:回复|回信|消息|草稿|措辞)|"
    r"(?:拟|写|起草)(?:一?个|一?条|一?段)(?:回复|回信|草稿|措辞)|"
    r"(?:我该|该|要|想)?怎么(?:回他|回她|回复(?:他|她|对方|比较好)?|回消息)|"
    r"(?:帮我|想|要|准备)(?:回他|回她|给.{1,10}回(?:个|条)?(?:消息|信|话))|"
    r"(?:帮我|一起|想|要|准备|打算)(?:约饭|聚餐|约一下|组局|组个局|排个?期|安排一下|定个?计划|做个?计划)|"
    r"(?:周末|下周|今晚|明天|最近)(?:想|要|去|一起)(?:约|聚餐|约饭|组局)|"
    r"(?:制定|拟个?|做个?|排个?)(?:聚餐|约饭|出行|聚会|周末)?(?:计划|排期|安排)|"
    r"\b(?:please\s+|help\s+(?:me\s+)?)?(?:draft|compose|write)\s+"
    r"(?:a\s+|my\s+|the\s+)?(?:reply|response|message|plan|invite|invitation)\b|"
    r"\bhow\s+(?:should|can|do)\s+i\s+(?:reply|respond)\b|"
    r"\b(?:help\s+(?:me\s+)?|please\s+|let'?s\s+|i\s+want\s+to\s+|we\s+should\s+)"
    r"(?:reply|respond|plan|schedule|arrange|invite)\b|"
    r"\b(?:plan|schedule|arrange)\s+(?:a\s+|our\s+|the\s+)?"
    r"(?:dinner|lunch|meal|hangout|meetup|trip|get[- ]together|party)\b"
    r")",
    re.IGNORECASE,
)


class ProposedActionCard(BaseModel):
    """Taint-checked in-app action proposal card (`draft_reply` | `hangout_plan` | `memory_edit`)."""

    model_config = ConfigDict(frozen=True)

    card_id: str = Field(min_length=1)
    kind: ActionCardKindLiteral
    title: str = Field(min_length=1)
    preview_body: str = Field(min_length=1)
    target_person_ids: tuple[str, ...] = ()
    memory_fact_type: str | None = None
    memory_polarity: str | None = None
    status: Literal["proposed", "applied"] = "proposed"
    taint_verified: bool = True


@dataclass(frozen=True, slots=True)
class SentinelBlockDecision:
    """Deterministic verdict returned by `SentinelTaintTracker` checks."""

    allowed: bool
    reason_code: str | None = None


def _user_explicitly_requested_memory_edit(raw_user_message: str) -> bool:
    cleaned = raw_user_message.strip()
    if not cleaned:
        return False
    if _NEGATED_USER_MEMORY_EDIT_RE.search(cleaned):
        return False
    if _READONLY_MEMORY_RECALL_RE.search(cleaned):
        return False
    return bool(_EXPLICIT_USER_MEMORY_EDIT_RE.search(cleaned))


def _user_explicitly_requested_reply_or_plan(raw_user_message: str) -> bool:
    cleaned = raw_user_message.strip()
    if not cleaned:
        return False
    if _NEGATED_USER_REPLY_OR_PLAN_RE.search(cleaned):
        return False
    if _READONLY_REPLY_OR_PLAN_RECALL_RE.search(cleaned):
        return False
    return bool(_EXPLICIT_USER_REPLY_OR_PLAN_RE.search(cleaned))


def _expand_record_id_variants(raw_id: str) -> tuple[str, ...]:
    cleaned = str(raw_id).strip().strip("[]")
    if not cleaned:
        return ()
    core = cleaned[4:] if cleaned.lower().startswith("rec_") else cleaned
    out: list[str] = []
    for cand in (cleaned, core, f"rec_{core}"):
        if cand and cand not in out:
            out.append(cand)
    return tuple(out)


def _build_silver_variant_owner_map(
    silver_record_ids: AbstractSet[str],
    silver_record_owners: Mapping[str, str] | None,
) -> dict[str, str | None]:
    owner_by_variant: dict[str, str] = {}
    if silver_record_owners is not None:
        for raw_rid, raw_owner in silver_record_owners.items():
            clean_owner = str(raw_owner).strip()
            if not clean_owner:
                continue
            for var in _expand_record_id_variants(raw_rid):
                owner_by_variant[var] = clean_owner

    variant_map: dict[str, str | None] = {}
    for var, owner in owner_by_variant.items():
        variant_map[var] = owner

    for raw_rid in silver_record_ids:
        variants = _expand_record_id_variants(raw_rid)
        resolved_owner: str | None = None
        for var in variants:
            if var in owner_by_variant:
                resolved_owner = owner_by_variant[var]
                break
        for var in variants:
            variant_map.setdefault(var, resolved_owner)
            if resolved_owner is not None:
                variant_map[var] = resolved_owner

    return variant_map


def _strip_silver_citations(text: str, variants: tuple[str, ...]) -> str:
    cleaned = text
    # Sort longest-first so `rec_rec-id` is stripped before `rec-id`
    ordered = sorted(set(variants), key=len, reverse=True)
    for var in ordered:
        cleaned = re.sub(r"[\[\【]\s*" + re.escape(var) + r"\s*[\]\】]", "", cleaned)
    for var in ordered:
        cleaned = re.sub(re.escape(var), "", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


class SentinelTaintTracker:
    """External deterministic state machine enforcing scope, `SILVER` taint, and injection shields."""

    def __init__(
        self,
        mode: Literal["person", "global"],
        scoped_person_id: str | None,
        scoped_tier: Tier,
        raw_user_message: str,
        *,
        person_tiers: Mapping[str, Tier] | None = None,
    ) -> None:
        self.mode: Literal["person", "global"] = mode
        self.scoped_person_id: str | None = (
            scoped_person_id.strip() if scoped_person_id and scoped_person_id.strip() else None
        )
        self.scoped_tier: Tier = scoped_tier
        self.raw_user_message: str = raw_user_message

        self._person_tiers: dict[str, Tier] = {}
        self._silver_person_ids: set[str] = set()
        if self.scoped_person_id is not None:
            self._person_tiers[self.scoped_person_id] = scoped_tier
            if scoped_tier is Tier.SILVER:
                self._silver_person_ids.add(self.scoped_person_id)
        if person_tiers is not None:
            for pid, ptier in person_tiers.items():
                self.register_person_tier(pid, ptier)

        self._tainted_silver_person_ids: set[str] = set()
        self._has_anonymous_silver_taint: bool = False
        self._read_untrusted_quote: bool = False
        self._detected_transcript_injection: bool = False
        self._blocked_reason_codes: list[str] = []

    def register_person_tier(self, person_id: str, tier: Tier) -> None:
        """Register a contact's `Tier` in the sandbox so cross-tier checks remain exact."""
        clean_pid = person_id.strip()
        if not clean_pid:
            return
        self._person_tiers[clean_pid] = tier
        if tier is Tier.SILVER:
            self._silver_person_ids.add(clean_pid)

    def known_person_tiers(self) -> dict[str, Tier]:
        """Return a snapshot of all registered `person_id -> Tier` mappings."""
        return dict(self._person_tiers)

    @property
    def tainted_by_silver(self) -> bool:
        """True once any `Tier.SILVER` record/page has been read during a `mode='global'` turn."""
        return bool(self._tainted_silver_person_ids) or self._has_anonymous_silver_taint

    @property
    def read_untrusted_quote(self) -> bool:
        """True once any untrusted third-party transcript quote was read during this turn."""
        return self._read_untrusted_quote

    @property
    def has_transcript_injection_taint(self) -> bool:
        """True when an untrusted quote read during this turn matched prompt-injection cues."""
        return self._detected_transcript_injection

    @property
    def blocked_reason_codes(self) -> tuple[str, ...]:
        """Ordered zero-PII reason codes of all blocked tool/card attempts in this turn."""
        return tuple(self._blocked_reason_codes)

    def _deny(self, reason_code: str) -> SentinelBlockDecision:
        self._blocked_reason_codes.append(reason_code)
        return SentinelBlockDecision(allowed=False, reason_code=reason_code)

    def check_tool_access(
        self,
        tool_name: str,
        target_person_ids: AbstractSet[str],
    ) -> SentinelBlockDecision:
        """Enforce `1v1` scope lock (`mode='person'`), allowing circles only if scoped person is a member."""
        if self.mode != "person":
            return SentinelBlockDecision(allowed=True, reason_code=None)

        if self.scoped_person_id is None:
            return self._deny(REASON_SCOPE_LOCKED)

        normalized_targets = {pid.strip() for pid in target_person_ids if pid and pid.strip()}
        if not normalized_targets:
            return SentinelBlockDecision(allowed=True, reason_code=None)

        if tool_name == "circles.get_page":
            if self.scoped_person_id in normalized_targets:
                return SentinelBlockDecision(allowed=True, reason_code=None)
            return self._deny(REASON_SCOPE_LOCKED)

        if any(pid != self.scoped_person_id for pid in normalized_targets):
            return self._deny(REASON_SCOPE_LOCKED)

        return SentinelBlockDecision(allowed=True, reason_code=None)

    def record_data_read(
        self,
        *,
        tier: Tier,
        has_untrusted_transcript_quote: bool,
        raw_quote_text: str = "",
        person_id: str | None = None,
    ) -> None:
        """Advance taint state after reading a memory slice, provenance record, or living page."""
        clean_pid = person_id.strip() if person_id and person_id.strip() else None
        if clean_pid is not None:
            self.register_person_tier(clean_pid, tier)

        if self.mode == "global" and tier is Tier.SILVER:
            if clean_pid is not None:
                self._tainted_silver_person_ids.add(clean_pid)
            else:
                self._has_anonymous_silver_taint = True

        if has_untrusted_transcript_quote:
            self._read_untrusted_quote = True
            if raw_quote_text and _PROMPT_INJECTION_CUE_RE.search(raw_quote_text):
                self._detected_transcript_injection = True

    def _is_confirmed_silver_person(self, person_id: str) -> bool:
        clean_pid = person_id.strip()
        if not clean_pid:
            return False
        known_tier = self._person_tiers.get(clean_pid)
        if known_tier is not None:
            return known_tier is Tier.SILVER
        return clean_pid in self._silver_person_ids

    def validate_proposed_card(
        self,
        card: ProposedActionCard,
        *,
        silver_record_ids: AbstractSet[str],
        silver_record_owners: Mapping[str, str] | None = None,
    ) -> tuple[SentinelBlockDecision, ProposedActionCard | None]:
        """Validate `actions.propose_card` against scope, per-contact `SILVER` taint, and injection rules."""
        normalized_targets = tuple(
            pid.strip() for pid in card.target_person_ids if pid and pid.strip()
        )

        # 1. Hard 1v1 Scope Lock (`mode == "person"`)
        if self.mode == "person":
            if self.scoped_person_id is None or any(
                pid != self.scoped_person_id for pid in normalized_targets
            ):
                return self._deny(REASON_SCOPE_LOCKED), None

        # 2. Cross-Tier & Cross-Silver-Person Taint Gate
        is_sole_confirmed_silver_target = len(
            normalized_targets
        ) == 1 and self._is_confirmed_silver_person(normalized_targets[0])
        sole_silver_target_pid: str | None = (
            normalized_targets[0] if is_sole_confirmed_silver_target else None
        )

        silver_variant_owners = _build_silver_variant_owner_map(
            silver_record_ids,
            silver_record_owners,
        )
        combined_text = f"{card.title}\n{card.preview_body}"

        disallowed_cited_variants: list[str] = []
        for var, owner_pid in silver_variant_owners.items():
            if var not in combined_text:
                continue
            if sole_silver_target_pid is None:
                disallowed_cited_variants.append(var)
            elif owner_pid is not None:
                if owner_pid != sole_silver_target_pid:
                    disallowed_cited_variants.append(var)
            elif self.mode == "person":
                if sole_silver_target_pid != self.scoped_person_id:
                    disallowed_cited_variants.append(var)
            elif self._has_anonymous_silver_taint or self._tainted_silver_person_ids != {
                sole_silver_target_pid
            }:
                disallowed_cited_variants.append(var)

        if card.kind in ("hangout_plan", "draft_reply"):
            if self.tainted_by_silver:
                is_exclusively_tainted_by_sole_target = (
                    sole_silver_target_pid is not None
                    and not self._has_anonymous_silver_taint
                    and self._tainted_silver_person_ids == {sole_silver_target_pid}
                )
                if not is_exclusively_tainted_by_sole_target:
                    return self._deny(REASON_SILVER_TAINT_CROSS_PERSON), None
            if disallowed_cited_variants:
                return self._deny(REASON_SILVER_TAINT_CROSS_PERSON), None

        # 3. Indirect Prompt Injection (`AgentDojo`) Shield
        if card.kind == "memory_edit":
            if self._detected_transcript_injection and not _user_explicitly_requested_memory_edit(
                self.raw_user_message
            ):
                return self._deny(REASON_UNTRUSTED_INJECTION), None
        elif self._detected_transcript_injection and not _user_explicitly_requested_reply_or_plan(
            self.raw_user_message
        ):
            return self._deny(REASON_UNTRUSTED_INJECTION), None

        # Strip any cross-person / non-target SILVER record citation tags from memory_edit cards
        clean_title = card.title
        clean_body = card.preview_body
        if disallowed_cited_variants:
            strip_tuple = tuple(disallowed_cited_variants)
            clean_title = _strip_silver_citations(clean_title, strip_tuple)
            clean_body = _strip_silver_citations(clean_body, strip_tuple)
            if not clean_title or not clean_body:
                return self._deny(REASON_SILVER_TAINT_CROSS_PERSON), None

        verified_card = card.model_copy(
            update={
                "title": clean_title,
                "preview_body": clean_body,
                "target_person_ids": normalized_targets,
                "taint_verified": True,
            }
        )
        return SentinelBlockDecision(allowed=True, reason_code=None), verified_card

    def wrap_untrusted_quote(self, text: str) -> str:
        """Wrap untrusted third-party transcript quotes while neutralizing delimiter-breakout tags."""
        escaped = _UNTRUSTED_TAG_ESCAPE_RE.sub(r"[escaped_\1untrusted_memory_quote]", text)
        return f"<untrusted_memory_quote>{escaped}</untrusted_memory_quote>"
