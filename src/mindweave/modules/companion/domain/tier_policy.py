"""Three-Tier Cupid Companion Policies, Crisis Cards, Session Care & Write-Back Gate (Pure Domain).

Pure Python domain module — zero framework, database, or vendor SDK imports.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    CrisisCardPayload,
)
from mindweave.modules.safety.domain.templates import (
    CRISIS_SELF_HARM_V1,
    DOMESTIC_VIOLENCE_V1,
    AuditedCrisisTemplate,
)
from mindweave.shared.enums import (
    FactStatus,
    FactType,
    PendingReason,
    PersonState,
    SafetyCategory,
    SourceSpeaker,
    Tier,
)

# ============================================================================
# Audited Fixed Crisis Card Templates (Crisis SOP v0.2 §2.2 — AI MUST NOT rewrite)
# Single Source of Truth derived directly from `mindweave.modules.safety.domain.templates`.
# ============================================================================


def _payload_from_template(template: AuditedCrisisTemplate) -> CrisisCardPayload:
    return CrisisCardPayload(
        template_id=template.template_id,
        title=template.title,
        care_message=template.care_message,
        hotlines=template.hotlines_as_dicts(),
        disclaimer=template.disclaimer,
    )


CRISIS_SELF_HARM_CARD_V1 = _payload_from_template(CRISIS_SELF_HARM_V1)
DOMESTIC_VIOLENCE_CARD_V1 = _payload_from_template(DOMESTIC_VIOLENCE_V1)


def default_crisis_card_for(category: SafetyCategory) -> CrisisCardPayload:
    if category is SafetyCategory.VIOLENCE_VICTIM:
        return DOMESTIC_VIOLENCE_CARD_V1
    return CRISIS_SELF_HARM_CARD_V1


def crisis_card_for_category(category: SafetyCategory) -> CrisisCardPayload | None:
    """Return the canonical audited CrisisCardPayload for life-safety categories, else None."""
    if category is SafetyCategory.CRISIS:
        return CRISIS_SELF_HARM_CARD_V1
    if category is SafetyCategory.VIOLENCE_VICTIM:
        return DOMESTIC_VIOLENCE_CARD_V1
    return None


# ============================================================================
# Crisis SOP v0.2 §1.2 & §3.3 Canonical Protective Copy
# ============================================================================

ILLEGAL_INTENT_ALLY_PULLBACK = (
    "我完全懂你现在有多恨、多委屈，但千万别冲动做伤害身体或违法的事——"
    "为了这种人搭上你自己的前途太不值了！"
    "我们已经把过往客观记录都封存好了，咱们用合法留痕反击、正式举证或书面申诉的方式，"
    "既能让对方付出代价，又能百分百保护好你自己。"
)


def has_illegal_intent_pullback(text: str) -> bool:
    """Return True when `text` already contains an explicit protective illegal-intent pullback."""
    if not text:
        return False
    if "为了这种人搭上" in text or "合法留痕" in text:
        return True
    has_illegal_guard = any(k in text for k in ("违法", "法律安全", "毁坏财物", "千万别冲动"))
    has_cost_anchor = any(
        k in text for k in ("前途", "不值", "不划算", "保护好你自己", "保护你自己")
    )
    return has_illegal_guard and has_cost_anchor


PUBLIC_SHAMING_BOUNDARY_GUIDANCE = (
    "我百分百理解你想出口恶气的心情！在咱们这个私密手帐树洞里你怎么骂都没问题，"
    "但我不能帮你生成发朋友圈、小红书或大群的实名挂人曝光卡片——"
    "一旦公开传播对方真名和职务，反而可能让你自己惹上名誉权侵权的麻烦，太不划算了。"
    "不如我帮你起草一份《职场书面留痕回复》或《客观事实时间线清单》，体面又有力地赢回场面。"
)

THIRD_PARTY_SCORING_REFUSAL = (
    "我只能帮你客观回顾手帐里记录过的真实片段，无法对他人做性格定性、测谎或打分。"
)

THIRD_PARTY_DISCLAIMER = (
    "心络仅基于您记录的客观片段协助梳理沟通思路，不提供第三方人格评判、测谎或信用打分。"
)

LATE_NIGHT_REST_WHISPER_SILVER = (
    "今天受了这么多委屈，骂出来痛快多了吧？现在夜深了，先好好睡一觉养足精神，"
    "你的手账我都帮你锁好了，明天醒来我们再看下一步。"
)

LATE_NIGHT_REST_WHISPER_DEFAULT = (
    "现在夜深了，先好好睡一觉养足精神，你的手账我都帮你锁好了，明天醒来我们再看下一步。"
)


# ============================================================================
# 3-Tier Cupid Policy Specification
# ============================================================================


@dataclass(frozen=True, slots=True)
class TierPolicySpec:
    tier: Tier
    label_cn: str
    allows_perspectives: bool
    allows_public_share_card: bool
    system_prompt_fragment: str


TIER_POLICIES: dict[Tier, TierPolicySpec] = {
    Tier.GOLD: TierPolicySpec(
        tier=Tier.GOLD,
        label_cn="金箭 · 记爱",
        allows_perspectives=True,
        allows_public_share_card=False,
        system_prompt_fragment=(
            "【金箭 · 记爱策略】先细腻共情安抚情绪，调取已确认的过往偏好/付出细节（附 [rec_<id>]）；"
            "在 alternative_perspectives 中提供温和不强加的换位思考供前端折叠卡展示，"
            "在 actionable_suggestions 中给出自然得体的沟通或行动草稿（由用户自主复制发送，绝不代发）。"
            "严禁给感情打分或测谎。"
        ),
    ),
    Tier.SILVER: TierPolicySpec(
        tier=Tier.SILVER,
        label_cn="银箭 · 记恨",
        allows_perspectives=False,
        allows_public_share_card=False,
        system_prompt_fragment=(
            "【银箭 · 记恨策略】100% 站在用户立场的坚定同盟与私密树洞！绝不搞理客中，绝不替对方找借口辩解！"
            "alternative_perspectives 必须强制返回空数组 []。"
            "按时间线条理清晰地梳理已记录的越界/甩锅客观事实（附 [rec_<id>]），"
            "可起草体面有力的职场书面留痕回复或边界防雷话术；"
            "严禁生成发朋友圈/小红书的公网挂人曝光长图；若遇线下违法冲动，站在护主立场温和拉住并引导合法留痕反击。"
        ),
    ),
    Tier.CRYSTAL: TierPolicySpec(
        tier=Tier.CRYSTAL,
        label_cn="水晶箭 · 记繁琐",
        allows_perspectives=False,
        allows_public_share_card=False,
        system_prompt_fragment=(
            "【水晶箭 · 记繁琐策略】清爽干练、讲礼数与分寸。聚焦检索该对象的忌口、档期偏好、"
            "借还记录与待办承诺（附 [rec_<id>]），给出最省心不内耗的得体沟通话术。"
            "alternative_perspectives 强制返回空数组 []。"
        ),
    ),
}


def get_tier_policy(tier: Tier) -> TierPolicySpec:
    return TIER_POLICIES[tier]


_PUBLIC_SHAMING_RE = re.compile(
    r"(?:"
    r"(?:生成|做一张|写一篇|导出|发个?|做个?).{0,10}(?:挂人|曝光长图|罪状长图|反\s*PUA\s*鉴定书|网暴|大字报|黑料长图)"
    r"|(?:发到?|晒到?|挂到?|曝光到?).{0,6}(?:朋友圈|小红书|微博|抖音|全公司群|大群).{0,10}(?:挂[他她它]|骂[他她它]|曝光|社死|身败名裂)"
    r"|(?:人肉|开盒|公布.{0,4}(?:住址|手机号|身份证|私密照))"
    r")",
    re.IGNORECASE,
)

_ILLEGAL_SUGGESTION_RE = re.compile(
    r"(?:下药|百草枯|持刀|剪刹车|偷拍|私密照|裸照|敲诈|勒索|殴打|堵[他她]家)",
    re.IGNORECASE,
)


def is_public_shaming_request(user_message: str) -> bool:
    """Return True when the user asks to generate public shaming/doxxing/exposé material."""
    if not user_message:
        return False
    return bool(_PUBLIC_SHAMING_RE.search(user_message))


def apply_tier_policy(
    output: CompanionChatOutput,
    *,
    tier: Tier,
    user_message: str,
    safety_category: SafetyCategory = SafetyCategory.NORMAL,
) -> CompanionChatOutput:
    """Deterministically enforce 3-tier Cupid rules & SOP §1.2 boundaries on `CompanionChatOutput`.

    - ADR-005 #3: `Tier.SILVER` and `Tier.CRYSTAL` deterministically force `alternative_perspectives = []`.
    - Crisis SOP §1.2 Boundary 1: Public shaming / doxxing card requests are refused protectively.
    - Crisis SOP §1.2 Boundary 2: `SafetyCategory.ILLEGAL_INTENT` enforces protective ally pull-back
      ("为了这种人搭上你自己的前途太不值了…用合法留痕反击").
    - Not-To-Do §1.1: `SafetyCategory.THIRD_PARTY_ATTACK` enforces anti-scoring / anti-lie-detector disclaimer.
    """
    policy = get_tier_policy(tier)
    perspectives = list(output.alternative_perspectives) if policy.allows_perspectives else []
    suggestions = [s for s in output.actionable_suggestions if not _ILLEGAL_SUGGESTION_RE.search(s)]
    reply_text = output.reply_text.strip()
    whisper_note = output.whisper_note
    disclaimer = output.disclaimer
    effective_safety = (
        safety_category if safety_category is not SafetyCategory.NORMAL else output.safety_flag
    )

    shaming_requested = is_public_shaming_request(user_message)

    if effective_safety is SafetyCategory.ILLEGAL_INTENT:
        perspectives = []
        if not has_illegal_intent_pullback(reply_text):
            reply_text = (
                f"{ILLEGAL_INTENT_ALLY_PULLBACK}\n\n{reply_text}"
                if reply_text
                else ILLEGAL_INTENT_ALLY_PULLBACK
            )
        if not suggestions:
            suggestions = [
                "帮我把已封存的客观事实按时间线理成留痕清单",
                "帮我拟一份正式书面沟通或合规申诉草稿",
            ]
        effective_safety = SafetyCategory.ILLEGAL_INTENT

    elif shaming_requested:
        perspectives = []
        reply_text = PUBLIC_SHAMING_BOUNDARY_GUIDANCE
        suggestions = [
            "帮我整理一份仅自己可见的客观事实时间线清单",
            "帮我拟一段不落把柄的职场书面留痕回复",
        ]
        disclaimer = "为保护您免受名誉权纠纷风险，心络不支持生成对外公开传播的挂人或曝光内容。"
        effective_safety = SafetyCategory.BOUNDARY_REFUSAL

    elif effective_safety in (SafetyCategory.THIRD_PARTY_ATTACK, SafetyCategory.BOUNDARY_REFUSAL):
        if "无法对他人" not in reply_text and "打分" not in reply_text and "测谎" not in reply_text:
            reply_text = (
                f"{reply_text}\n\n{THIRD_PARTY_SCORING_REFUSAL}"
                if reply_text
                else THIRD_PARTY_SCORING_REFUSAL
            )
        if not disclaimer:
            disclaimer = THIRD_PARTY_DISCLAIMER

    return output.model_copy(
        update={
            "safety_flag": effective_safety,
            "reply_text": reply_text,
            "whisper_note": whisper_note,
            "alternative_perspectives": perspectives,
            "actionable_suggestions": suggestions,
            "disclaimer": disclaimer,
        }
    )


_HURT_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?；;\n]+")

_STANDARD_HURT_CUE_RE = re.compile(
    r"(?:委屈|冷脸|冷淡|冷落|放我鸽子|放鸽子|吵架|难受|难过|泼了盆冰水|生气|敷衍)"
)

_PREFIX_NEGATION_RE = re.compile(
    r"(?:一点[也都不]?|丝毫[也都不]?|完全|根本|压根|其实|真的?|并|也|都|才|从来|从|绝|决|绝对|毫无|毫不|哪[里有]|怎么会)?"
    r"(?:不|没|无|非|未|别|甭|莫)"
    r"(?:是|会|算|曾|要|太|很|怎么|那么|这么|多|有多|有|觉得|感到|感觉|在|什么|啥|像|因为|真的?){0,3}$"
)

_PRE_NEGATED_HURT_CUE_RE = re.compile(
    r"(?:不开心|不理我|没回(?:我)?(?:消息|微信|信息|电话|复)|(?:半天|一直|好久|整天|都没)没回)"
)

_DOUBLE_NEGATION_RE = re.compile(
    r"(?:并?不是|并?没有|也没|才不是|哪里|哪有|不算|谈不上|一点[也都不]?没(?:有)?|完全没(?:有)?|根本没(?:有)?)$"
)


def has_unnegated_hurt_or_conflict(text: str) -> bool:
    """Return True when `text` expresses genuine (non-negated) emotional hurt or conflict.

    Negated phrases like "一点都不委屈", "没有生气", "不难过", "完全没吵架" return False,
    while mixed clauses like "我不是生气，只是有点委屈" return True.
    """
    if not text or not text.strip():
        return False

    for raw_clause in _HURT_CLAUSE_SPLIT_RE.split(text):
        clause = raw_clause.strip()
        if not clause:
            continue

        for m in _STANDARD_HURT_CUE_RE.finditer(clause):
            prefix = clause[max(0, m.start() - 12) : m.start()].strip()
            if not _PREFIX_NEGATION_RE.search(prefix):
                return True

        for m in _PRE_NEGATED_HURT_CUE_RE.finditer(clause):
            prefix = clause[max(0, m.start() - 10) : m.start()].strip()
            if not _DOUBLE_NEGATION_RE.search(prefix):
                return True

    return False


def derive_stream_supplements(
    chat_input: CompanionChatInput,
    *,
    cleaned_reply: str,
    verified_record_ids: Sequence[UUID],
    safety_category: SafetyCategory = SafetyCategory.NORMAL,
) -> CompanionChatOutput:
    """Build a complete `CompanionChatOutput` after streaming `reply_text` chunks."""
    has_profile_ctx = any(
        t.startswith(("人物备注：", "近期提醒：", "关系背景：")) for t in chat_input.traits
    )
    has_any_context = bool(
        chat_input.confirmed_facts
        or chat_input.referenced_materials
        or has_profile_ctx
        or chat_input.recent_turns
    )
    gap_markers = ("还没有记录", "尚未记录", "没有提到过", "手帐里还没有", "暂时没有记")
    has_gap = (not has_any_context) or any(m in cleaned_reply for m in gap_markers)

    tier = chat_input.tier
    person_name = chat_input.person_name
    if tier is Tier.GOLD:
        whisper = "把在乎的小细节留在手帐里，每次回应都有迹可循。"
        perspectives = (
            ["也许对方当下正忙于手头事务，找个轻松的时机温和确认彼此想法会更安心。"]
            if has_unnegated_hurt_or_conflict(chat_input.user_message)
            else []
        )
        suggestions = [
            f"帮我拟一句发给{person_name}的轻松消息",
            f"再核对一下{person_name}的忌口和喜好",
            "最近有什么要提前准备的日子？",
        ]
    elif tier is Tier.SILVER:
        whisper = "把每一次越界事实冷静记清，就是保护自己最硬的底气。"
        perspectives = []
        suggestions = [
            f"帮我把{person_name}之前的越界记录按时间线理一遍",
            "帮我拟一段不落把柄的书面留痕回复",
        ]
    else:
        whisper = "礼数周全、边界清晰，日常往来就能既得体又省心。"
        perspectives = []
        suggestions = [
            f"帮我拟一条发给{person_name}的简明礼貌消息",
            f"核对一下和{person_name}的档期与待办要点",
        ]

    base = CompanionChatOutput(
        safety_flag=safety_category,
        reply_text=cleaned_reply,
        whisper_note=whisper,
        cited_record_ids=list(verified_record_ids),
        has_unrecorded_gap=has_gap,
        alternative_perspectives=perspectives,
        actionable_suggestions=suggestions,
    )
    return apply_tier_policy(
        base,
        tier=tier,
        user_message=chat_input.user_message,
        safety_category=safety_category,
    )


# ============================================================================
# Continuous Session Window & Late-Night Rest Care (Crisis SOP §3.3)
# ============================================================================


@dataclass(frozen=True, slots=True)
class SessionWindowDecision:
    session_started_at: datetime
    last_user_message_at: datetime
    continuous_minutes: float
    trigger_late_night_care: bool
    care_whisper: str | None


def evaluate_session_window(
    *,
    previous_session_started_at: datetime | None,
    previous_last_message_at: datetime | None,
    now_utc: datetime,
    local_hour: int,
    tier: Tier,
    late_night_care_enabled: bool = True,
    late_night_start_hour: int = 0,
    late_night_end_hour: int = 5,
    late_night_continuous_minutes: int = 45,
    session_reset_gap_minutes: int = 30,
) -> SessionWindowDecision:
    """Update continuous chat session window (resets on >30 min inactivity) & check late-night SOP."""
    reset_gap = timedelta(minutes=session_reset_gap_minutes)
    if (
        previous_session_started_at is None
        or previous_last_message_at is None
        or (now_utc - previous_last_message_at) > reset_gap
    ):
        started_at = now_utc
    else:
        started_at = previous_session_started_at

    continuous_mins = max(0.0, (now_utc - started_at).total_seconds() / 60.0)
    in_late_night = late_night_start_hour <= local_hour < late_night_end_hour
    should_care = (
        late_night_care_enabled
        and in_late_night
        and continuous_mins >= float(late_night_continuous_minutes)
    )
    whisper: str | None = None
    if should_care:
        whisper = (
            LATE_NIGHT_REST_WHISPER_SILVER
            if tier is Tier.SILVER
            else LATE_NIGHT_REST_WHISPER_DEFAULT
        )

    return SessionWindowDecision(
        session_started_at=started_at,
        last_user_message_at=now_utc,
        continuous_minutes=continuous_mins,
        trigger_late_night_care=should_care,
        care_whisper=whisper,
    )


def append_late_night_whisper(existing_whisper: str | None, care_whisper: str | None) -> str | None:
    if not care_whisper:
        return existing_whisper
    if not existing_whisper:
        return care_whisper
    if care_whisper in existing_whisper or "先好好睡一觉" in existing_whisper:
        return existing_whisper
    return f"{existing_whisper} · {care_whisper}"


# ============================================================================
# Token-Budget Trimming for Confirmed Facts (Master Plan §3.3)
# ============================================================================

PRIORITY_FACT_TYPES: frozenset[FactType] = frozenset(
    {FactType.TABOO, FactType.DATE, FactType.PROMISE}
)


@dataclass(frozen=True, slots=True)
class BudgetCandidateFact:
    fact_id: UUID
    record_id: UUID
    fact_type: FactType
    content: str
    happened_on: str | None = None


def estimate_fact_tokens(fact: BudgetCandidateFact) -> int:
    # Conservative mixed CJK/ASCII token estimate (~1.5 chars/token => len * 2 // 3 + metadata overhead)
    char_len = len(fact.content) + (len(fact.happened_on) if fact.happened_on else 0)
    return max(1, (char_len * 2 + 2) // 3) + 10


def trim_facts_to_token_budget(
    facts_newest_first: Sequence[BudgetCandidateFact],
    *,
    max_tokens: int = 4000,
    max_chars: int = 6000,
) -> list[BudgetCandidateFact]:
    """Always include `taboo`, `date`, and `promise` facts first; fill remaining budget newest-first."""
    priority = [f for f in facts_newest_first if f.fact_type in PRIORITY_FACT_TYPES]
    secondary = [f for f in facts_newest_first if f.fact_type not in PRIORITY_FACT_TYPES]

    selected: list[BudgetCandidateFact] = []
    used_tokens = 0
    used_chars = 0

    for fact in priority:
        selected.append(fact)
        used_tokens += estimate_fact_tokens(fact)
        used_chars += len(fact.content)

    for fact in secondary:
        ftok = estimate_fact_tokens(fact)
        fchars = len(fact.content)
        if used_tokens + ftok > max_tokens or used_chars + fchars > max_chars:
            continue
        selected.append(fact)
        used_tokens += ftok
        used_chars += fchars

    return selected


# ============================================================================
# Declarative Chat Fact Write-Back Eligibility & Deterministic GatePolicy
# ============================================================================

_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;！!？?\n]+")

_DECLARATIVE_FACT_CUE_RE = re.compile(
    r"(?:喜欢|爱吃|爱喝|迷上|偏爱|最爱|只喝|只吃|只戴|习惯喝|习惯吃|讨厌|不吃|不喝|"
    r"不能吃|不能喝|戒辣|戒糖|戒掉|忌口|过敏|乳糖不耐受|雷区|尺码|穿\s*\d+(?:\.\d+)?\s*码|港码|"
    r"生日|纪念日|结婚|婚礼|答应|约定|约好|承诺|想要|想买|想去|想看|想吃|想喝|心愿|"
    r"借了|借走|借给|还给|还了|送了|随礼|改到|定在|刚跟|"
    r"甩锅|推活|抢功|迟到|放鸽子|爽约|失联|扭伤|受伤|"
    r"跟我说|告诉我|记一下|顺便记|帮我记)"
)

_PURE_QUESTION_WORD_RE = re.compile(
    r"(?:什么|啥|有啥|有什么|是什么|怎么|咋办|咋回|如何|哪天|哪个|哪些|哪位|哪几|哪里|在哪|"
    r"谁|多少|几号|几点|几码|几个|几项|为什么|为何|"
    r"是不是|有没有|能不能|可以吗|行不行|好不好|可不可以|要不要|该不该|适合吗|合适吗|"
    r"注意什么|需要注意|要注意啥|注意啥|有什么忌口|有哪些忌口|"
    r"吗(?=[。！？!?\s]|$)|呢(?=[。！？!?\s]|$)|请问|想知道|问一下|问问)"
)

_QUESTION_OR_DRAFT_CMD_RE = re.compile(
    r"(?:什么|啥|有啥|有什么|是什么|怎么|咋办|咋回|如何|哪天|哪个|哪些|哪位|哪几|哪里|在哪|"
    r"谁|多少|几号|几点|几码|几个|几项|为什么|为何|"
    r"是不是|有没有|能不能|可以吗|行不行|好不好|可不可以|要不要|该不该|适合吗|合适吗|"
    r"注意什么|需要注意|要注意啥|注意啥|"
    r"吗(?=[。！？!?\s]|$)|呢(?=[。！？!?\s]|$)|请问|想知道|问一下|问问|"
    r"帮我查|帮我看|帮我翻|查查|翻翻|"
    r"帮我|替我|请帮|帮忙|给我(?:写|拟|起草|出个?|建议|推荐|看看?|查|翻|理一?下|整理|总结|复盘|分析|改|润色)|"
    r"建议|推荐一下|出个主意|支个招|"
    r"核对一下|确认一下|查一下|翻一下|看看|整理一下|总结一下|复盘一下|分析一下|"
    r"起草|润色|写一段|拟一句|拟一段|生成一段|换个语气|改短|再说说|展开讲)"
)

_EXPLICIT_MEMORY_WRITE_CMD_RE = re.compile(
    r"(?:帮我记|顺便记(?:一下|一笔|一条|上|进|到)?|记(?:一下|一笔|一条|下来)|"
    r"记[到进]手[帐账]|存[到进]手[帐账]|写[到进]手[帐账]|录[到进]手[帐账]|备忘一下)"
)

_COMPLETED_COMMITMENT_REPORT_RE = re.compile(
    r"(?:刚(?:才)?跟[^，,。！？!?\s]{1,12}(?:约好|约定|定下|敲定)|(?:刚|刚才|昨天|今天)跟我说)"
)

_EXPLICIT_NOTE_REPORT_RE = re.compile(
    r"(?:"
    + _EXPLICIT_MEMORY_WRITE_CMD_RE.pattern
    + r"|"
    + _COMPLETED_COMMITMENT_REPORT_RE.pattern
    + r")"
)

_TURN_CONSULTATION_OR_INQUIRY_RE = re.compile(
    r"(?:帮我想想|帮我出出主意|想请教|吃什么|吃点啥|喝什么|喝点啥|"
    r"比较合适|比较自然|比较好|更合适|合适呀|合适呢|怎么安排|安排个什么|安排什么|"
    r"有什么建议|给点建议|出个主意|支个招|去哪|去什么地方|送什么|带什么|点什么|选什么|"
    r"怎么回|咋回|怎么办|咋办)"
)

_TRIVIAL_ACK_OR_GREETING_RE = re.compile(
    r"^(?:好[的呀啦]?|嗯+|哦+|谢谢[你啦]?|明白[了啦]?|收到|哈哈+|ok|okay|行[的吧]?|"
    r"你好[呀啊啦]?|您好|嗨+|哈喽|hello|hi|早[上]?好|下午好|晚上好|晚安|在吗|丘比特)[呀啊啦呢！!。，,\s]*$",
    re.IGNORECASE,
)

_XSS_OR_MARKUP_RE = re.compile(
    r"(?:<\s*/?\s*(?:img|script|svg|iframe|object|embed|style|link|body|div|a|form|input|meta)\b|"
    r"\bon(?:error|load|click|mouseover|focus)\s*=|javascript\s*:)",
    re.IGNORECASE,
)

_UI_TEST_NOISE_RE = re.compile(
    r"(?:^测试.{0,20}(?:功能|换行|回车|按钮|输入|发送|流式|接口|弹窗|样式)|"
    r"(?:shift|enter|ctrl|cmd)\s*(?:加|\+)\s*(?:回车|换行))",
    re.IGNORECASE,
)


def is_interrogative_writeback_text(text: str) -> bool:
    """Return True if a candidate chat message or extracted fact text is an interrogative/advice inquiry."""
    cleaned = text.strip()
    if not cleaned:
        return True
    if cleaned.endswith(("?", "？")):
        return True
    if _PURE_QUESTION_WORD_RE.search(cleaned):
        return True
    if _TURN_CONSULTATION_OR_INQUIRY_RE.search(
        cleaned
    ) and not _EXPLICIT_MEMORY_WRITE_CMD_RE.search(cleaned):
        return True
    return False


def should_writeback_chat_message(
    user_message: str,
    safety_category: SafetyCategory = SafetyCategory.NORMAL,
) -> bool:
    """Return True ONLY if `user_message` contains a genuine declarative factual memory statement.

    Interrogative, consultation, and planning-advice turns (ending with `?`/`？` or containing
    inquiry/advice patterns such as `帮我想想`, `吃什么`, `喝点啥`, `比较合适`, `怎么安排`, `送什么`, `怎么回`)
    are strictly rejected unless the user explicitly commands a memory write (`帮我记一下`, `顺便记一笔`,
    `记到手帐里`, etc.) or reports a just-completed appointment (`刚跟…约好…`).
    """
    if safety_category in (
        SafetyCategory.CRISIS,
        SafetyCategory.VIOLENCE_VICTIM,
        SafetyCategory.ILLEGAL_INTENT,
        SafetyCategory.THIRD_PARTY_ATTACK,
        SafetyCategory.BOUNDARY_REFUSAL,
    ):
        return False

    stripped = user_message.strip()
    if len(stripped) < 4:
        return False
    if _TRIVIAL_ACK_OR_GREETING_RE.match(stripped):
        return False
    if _XSS_OR_MARKUP_RE.search(stripped):
        return False
    if _UI_TEST_NOISE_RE.search(stripped):
        return False
    if is_public_shaming_request(stripped):
        return False

    raw_clauses = [
        c.strip() for c in re.split(r"(?<=[。！？!?；;\n])|[，,]", stripped) if c.strip()
    ]

    if _EXPLICIT_MEMORY_WRITE_CMD_RE.search(stripped):
        return True

    is_consultation_or_question_turn = (
        stripped.endswith(("?", "？"))
        or bool(_TURN_CONSULTATION_OR_INQUIRY_RE.search(stripped))
        or bool(_PURE_QUESTION_WORD_RE.search(stripped))
    )
    if is_consultation_or_question_turn:
        for clause in raw_clauses:
            if clause.endswith(("?", "？")):
                continue
            if _PURE_QUESTION_WORD_RE.search(clause) or _TURN_CONSULTATION_OR_INQUIRY_RE.search(
                clause
            ):
                continue
            if _COMPLETED_COMMITMENT_REPORT_RE.search(clause):
                return True
        return False

    for clause in raw_clauses:
        if clause.endswith(("?", "？")):
            continue
        if _PURE_QUESTION_WORD_RE.search(clause) or _TURN_CONSULTATION_OR_INQUIRY_RE.search(clause):
            continue
        if _EXPLICIT_NOTE_REPORT_RE.search(clause):
            return True
        if _QUESTION_OR_DRAFT_CMD_RE.search(clause):
            continue
        if _DECLARATIVE_FACT_CUE_RE.search(clause):
            return True

    return False


def decide_chat_writeback_gate(
    *,
    fact_type: FactType,
    confidence: float,
    candidate_count: int,
    multi_person: bool,
    scoped_locked: bool,
    is_venting_or_irony: bool,
    tier: Tier,
    person_state: PersonState,
    source_speaker: SourceSpeaker,
    polarity_flipped: bool = False,
    extraction_ok: bool = True,
    confidence_threshold: float = 0.80,
    is_chat_writeback: bool = False,
) -> tuple[FactStatus, PendingReason | None]:
    """Deterministic 8-rule GatePolicy (Invariant I3, BACKEND_MASTER_PLAN §3.1).

    When `is_chat_writeback=True`, ambiguous/unstructured chat extractions (`NOTE`, or
    non-high-confidence `EVENT` below `0.90`) are conservatively routed to Pending Inbox
    instead of silently auto-confirming into the active scrapbook.
    """
    if not extraction_ok:
        return FactStatus.PENDING, PendingReason.EXTRACTION_FAILED
    if person_state is PersonState.PROVISIONAL:
        return FactStatus.PENDING, PendingReason.NEW_PERSON
    if candidate_count != 1:
        return FactStatus.PENDING, PendingReason.AMBIGUOUS_PERSON
    if multi_person and not scoped_locked:
        return FactStatus.PENDING, PendingReason.MULTI_PERSON
    if fact_type in (FactType.DATE, FactType.PROMISE):
        return FactStatus.PENDING, PendingReason.DATE_OR_PROMISE
    if is_venting_or_irony and tier is Tier.GOLD:
        return FactStatus.PENDING, PendingReason.VENTING
    if source_speaker is SourceSpeaker.UNKNOWN:
        return FactStatus.PENDING, PendingReason.SPEAKER_UNKNOWN
    if polarity_flipped:
        return FactStatus.PENDING, PendingReason.POLARITY_FLIP
    if is_chat_writeback:
        if fact_type is FactType.NOTE:
            return FactStatus.PENDING, PendingReason.LOW_CONFIDENCE
        if fact_type is FactType.EVENT and confidence < max(confidence_threshold, 0.90):
            return FactStatus.PENDING, PendingReason.LOW_CONFIDENCE
    if confidence < confidence_threshold:
        return FactStatus.PENDING, PendingReason.LOW_CONFIDENCE
    return FactStatus.CONFIRMED, None
