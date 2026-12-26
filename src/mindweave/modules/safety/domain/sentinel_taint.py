"""External deterministic `Sentinel` privilege, scope & taint gate (pure domain).

Eliminates prompt-flattery and indirect transcript prompt-injection bypasses by keeping
cross-person scope locks, `Tier.SILVER` taint propagation, and `<untrusted_memory_quote>`
action-card gating 100% outside the LLM in deterministic Python.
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
    r"(?:不要|别|不用|不必|禁止|切勿|don'?t|do\s+not|never)\s*"
    r".{0,6}(?:记|记录|保存|修改|改|更新|备注|save|record|update|edit|modify)",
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
    r"\b(?:please\s+)?(?:save|record|remember|update|edit|modify|note\s+down)\b"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_USER_REPLY_OR_PLAN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"怎么回|回他|回她|回复|拟个|写个回复|草稿|措辞|"
    r"约饭|聚餐|排期|安排|计划|约一下|组局|"
    r"\b(?:draft|reply|respond|plan|schedule|invite)\b"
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
    return bool(_EXPLICIT_USER_MEMORY_EDIT_RE.search(cleaned))


def _user_explicitly_requested_reply_or_plan(raw_user_message: str) -> bool:
    cleaned = raw_user_message.strip()
    if not cleaned:
        return False
    return bool(_EXPLICIT_USER_REPLY_OR_PLAN_RE.search(cleaned))


def _normalize_silver_id_variants(silver_record_ids: AbstractSet[str]) -> tuple[str, ...]:
    variants: list[str] = []
    seen: set[str] = set()
    for raw in silver_record_ids:
        cleaned = str(raw).strip().strip("[]")
        if not cleaned:
            continue
        core = cleaned[4:] if cleaned.lower().startswith("rec_") else cleaned
        for cand in (cleaned, core, f"rec_{core}"):
            if cand and cand not in seen:
                seen.add(cand)
                variants.append(cand)
    return tuple(variants)


def _strip_silver_citations(text: str, variants: tuple[str, ...]) -> str:
    cleaned = text
    for var in variants:
        cleaned = re.sub(r"\[\s*" + re.escape(var) + r"\s*\]", "", cleaned)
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

        self._tainted_by_silver: bool = False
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

    @property
    def tainted_by_silver(self) -> bool:
        """True once `Tier.SILVER` records/pages have been read during a `mode='global'` turn."""
        return self._tainted_by_silver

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
        if person_id and person_id.strip():
            self.register_person_tier(person_id, tier)

        if self.mode == "global" and tier is Tier.SILVER:
            self._tainted_by_silver = True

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
    ) -> tuple[SentinelBlockDecision, ProposedActionCard | None]:
        """Validate `actions.propose_card` against scope, `SILVER` cross-person taint, and injection rules."""
        normalized_targets = tuple(
            pid.strip() for pid in card.target_person_ids if pid and pid.strip()
        )

        # 1. Hard 1v1 Scope Lock (`mode == "person"`)
        if self.mode == "person":
            if self.scoped_person_id is None or any(
                pid != self.scoped_person_id for pid in normalized_targets
            ):
                return self._deny(REASON_SCOPE_LOCKED), None

        # 2. Cross-Tier SILVER Taint Gate (`hangout_plan` / `draft_reply` & cross-person citations)
        silver_variants = _normalize_silver_id_variants(silver_record_ids)
        combined_text = f"{card.title}\n{card.preview_body}"
        cites_silver_record = any(var in combined_text for var in silver_variants)

        is_sole_confirmed_silver_target = len(
            normalized_targets
        ) == 1 and self._is_confirmed_silver_person(normalized_targets[0])

        if card.kind in ("hangout_plan", "draft_reply"):
            if self._tainted_by_silver and (
                len(normalized_targets) > 1 or not is_sole_confirmed_silver_target
            ):
                return self._deny(REASON_SILVER_TAINT_CROSS_PERSON), None
            if cites_silver_record and not is_sole_confirmed_silver_target:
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

        # Strip any stray SILVER record citation tags from non-Silver memory_edit cards
        clean_title = card.title
        clean_body = card.preview_body
        if cites_silver_record and not is_sole_confirmed_silver_target and silver_variants:
            clean_title = _strip_silver_citations(clean_title, silver_variants) or card.title
            clean_body = _strip_silver_citations(clean_body, silver_variants) or card.preview_body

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
