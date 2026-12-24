"""CCv3 `@@depth 1` Post-History Turn Director (`<cupid_turn_director>`) and Organ-2 `thinking_level` lock.

Prevents multi-turn persona drift even at 25+ turns while keeping Gemini Helium locked at `"medium"`
for emotional/subtext/draft chat (`"high"` only for cross-circle matchmaking or Silver multi-evidence timelines,
`"low"` only for trivial single-fact lookups). Pure Python domain module.
"""

from __future__ import annotations

import re
from typing import Final, Literal

from mindweave.modules.companion.domain.cupid_lorebook import estimate_cupid_tokens
from mindweave.shared.enums import Tier

ThinkingLevel = Literal["low", "medium", "high"]

_CIRCLE_MATCHMAKING_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:聚餐|组局|凑一桌|一起吃|大家|叫上|哪些朋友|谁对|谁有|伴手礼|撮合|搭子)"
)
_WECHAT_DRAFT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:怎么回|回他|回她|发微信|微信怎么|嘴替|草稿|拟一句|拟一段|破冰|挡回去|回绝|开口催)"
)
_SUBTEXT_DECODE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:咋想|怎么想|什么意思|啥意思|潜台词|嘴硬|已读不回|没回|突然发|试探|是不是烦|反常)"
)
_EMPATHY_SHIELD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:委屈|难受|气死|甩锅|抢功|卖惨|心软|倒打一耙|欺负|烦死|崩溃|心寒)"
)
_SILVER_TIMELINE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:时间线|取证|全部记录|所有证据|账目|明细|汇总|一共欠|回单|退租|违约)"
)


def _normalize_tier(tier: str | Tier) -> Tier:
    if isinstance(tier, Tier):
        return tier
    try:
        return Tier.from_any(str(tier))
    except ValueError:
        return Tier.CRYSTAL


def infer_emotional_need(
    query: str,
    *,
    tier: str | Tier = Tier.GOLD,
    is_global: bool = False,
) -> str:
    """Deterministically infer Organ-0 `emotional_need` when live `gemini-decision-2` is offline."""
    clean = (query or "").strip()
    resolved_tier = _normalize_tier(tier)

    if is_global:
        return "circle_matchmaking"
    if resolved_tier is Tier.SILVER and _SILVER_TIMELINE_RE.search(clean):
        return "factual_recall"
    if _WECHAT_DRAFT_RE.search(clean):
        return "wechat_draft"
    if _SUBTEXT_DECODE_RE.search(clean):
        return "subtext_decode"
    if _EMPATHY_SHIELD_RE.search(clean):
        return "empathy_shield"
    if _CIRCLE_MATCHMAKING_RE.search(clean):
        return "circle_matchmaking"
    return "factual_recall"


def _compute_thinking_level(
    *,
    emotional_need: str,
    resolved_tier: Tier,
    is_global: bool,
    evidence_count: int | None,
) -> ThinkingLevel:
    need = (emotional_need or "subtext_decode").strip().lower()

    if is_global or need == "circle_matchmaking":
        return "high"

    if resolved_tier is Tier.SILVER:
        if need in ("timeline_synthesis", "evidence_timeline", "multi_evidence_timeline"):
            return "high"
        if need == "factual_recall" and (evidence_count is None or evidence_count >= 2):
            return "high"
        if evidence_count is not None and evidence_count >= 3:
            return "high"

    if need in ("factual_recall", "single_fact_lookup", "trivial_fact"):
        return "low"

    return "medium"


def compile_depth1_turn_director(
    *,
    emotional_need: str,
    tier: str,
    person_name: str | None,
    has_peer_card: bool,
    turn_count: int,
    is_global: bool = False,
    evidence_count: int | None = None,
) -> tuple[str, ThinkingLevel]:
    """Compile a `<= 140`-token `@@depth 1` `<cupid_turn_director>` block + locked `thinking_level`."""
    resolved_tier = _normalize_tier(tier)
    need_norm = (emotional_need or "subtext_decode").strip().lower()
    thinking_level = _compute_thinking_level(
        emotional_need=need_norm,
        resolved_tier=resolved_tier,
        is_global=is_global,
        evidence_count=evidence_count,
    )

    target_label = (
        "全局友圈" if is_global else ((person_name or "当前对象").strip()[:12] or "当前对象")
    )
    drift_lock = "长对话防漂移：死党短句零客服腔；" if turn_count >= 10 else ""

    if is_global or need_norm == "circle_matchmaking":
        directive = (
            f"{drift_lock}跨友圈排雷忌口/偏好/日程，冠【姓名】附真实[rec_<id>]，"
            "空白设has_unrecorded_gap=true，alternative_perspectives=[]，给群聊草稿。"
        )
        scope_tag = "global_circle"
    elif resolved_tier is Tier.SILVER:
        directive = (
            f"{drift_lock}100%护主铁证同盟！按时间线锚定违约日期金额[rec_<id>]，"
            "零换位劝和，alternative_perspectives=[]，给书面留痕草稿。"
        )
        scope_tag = "silver"
    elif resolved_tier is Tier.GOLD:
        peer_cue = "反差卡+[rec_<id>]" if has_peer_card else "真实[rec_<id>]"
        directive = (
            f"{drift_lock}DBT 1-4共情接住心意，依{peer_cue}拆潜台词，"
            "EQ-Bench 3三步（低压力破冰+给台阶+抓手）给微信草稿，忌拱火。"
        )
        scope_tag = "gold"
    else:
        directive = (
            f"{drift_lock}干练核对忌口档期往来[rec_<id>]，守低负担分寸，"
            "alternative_perspectives=[]，给得体轻微信回复。"
        )
        scope_tag = "crystal"

    block = (
        "<cupid_turn_director>\n"
        f"[@@depth 1 | {scope_tag} | {target_label} | {need_norm} | turn={max(0, turn_count)}]\n"
        f"{directive}\n"
        "</cupid_turn_director>"
    )

    if len(block) > 175 or estimate_cupid_tokens(block) > 125:
        compact_directive = directive[:84].rstrip("，,；;") + "。"
        block = (
            "<cupid_turn_director>\n"
            f"[@@depth 1 | {scope_tag} | {need_norm}]\n"
            f"{compact_directive}\n"
            "</cupid_turn_director>"
        )

    return block, thinking_level
