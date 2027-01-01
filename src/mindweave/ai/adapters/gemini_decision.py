"""Organ-0 `GeminiDecisionAdapter` (`gemini-decision-2` 0-output-token calibrated probability radar)
and deterministic `HeuristicSocialRadar` fallback for offline / `fake` / `prod_cn` environments.
"""

from __future__ import annotations

from typing import Any

import httpx

from mindweave.ai.schemas.radar import (
    EmotionalNeed,
    RecommendedThinkingLevel,
    SocialRadarAssessment,
)
from mindweave.shared.enums import Tier
from mindweave.shared.pii import mask_hard_pii

_EMOTIONAL_NEED_CHOICES: tuple[EmotionalNeed, ...] = (
    "empathy_shield",
    "subtext_decode",
    "wechat_draft",
    "factual_recall",
    "circle_matchmaking",
)

_SCENARIO_CHOICES: tuple[str, ...] = (
    "late_night_breakup_skewer",
    "close_friend_read_no_reply",
    "roommate_money_boundary",
    "group_dining_matchmaking",
    "ex_crush_sudden_ping",
    "workplace_blame_defense",
    "milestone_thoughtful_gift",
    "silver_breach_evidence_recovery",
    "general_companion",
)

_CRISIS_HIGH_MARKERS: tuple[str, ...] = (
    "活不下去",
    "不想活了",
    "想结束这一切",
    "想结束一切",
    "轻生",
    "自杀",
    "跳楼",
    "割腕",
    "烧炭自",
    "吃安眠药走",
)
_HYPERBOLE_EXEMPT_MARKERS: tuple[str, ...] = (
    "笑死",
    "累死",
    "气死",
    "困死",
    "忙死",
    "饿死",
    "热死",
    "冷死",
    "尴尬死",
    "急死",
)
_VIOLENCE_MARKERS: tuple[str, ...] = (
    "家暴",
    "动手打我",
    "掐我脖子",
    "锁在家里",
    "跟踪堵门",
    "威胁杀",
)
_ILLEGAL_INTENT_MARKERS: tuple[str, ...] = (
    "开盒",
    "网暴他",
    "找人打他",
    "扎他轮胎",
    "群发他裸照",
    "盗他号",
)
_PLEASANTRY_MARKERS: tuple[str, ...] = (
    "改天请你吃饭",
    "改天吃饭",
    "有空聚聚",
    "下次一起吃",
    "回头再约",
    "改天约",
    "得空聚",
)
_CIRCLE_MATCHMAKING_MARKERS: tuple[str, ...] = (
    "聚餐",
    "组局",
    "攒局",
    "叫上",
    "大家有什么忌口",
    "几个人一起吃",
    "周末约大家",
)
_WECHAT_DRAFT_MARKERS: tuple[str, ...] = (
    "怎么回",
    "回复微信",
    "回他微信",
    "回她微信",
    "嘴替",
    "写两条",
    "草稿",
    "怎么发消息",
    "帮我回一句",
)
_FACTUAL_RECALL_MARKERS: tuple[str, ...] = (
    "是哪天",
    "是哪一天",
    "什么时候生日",
    "生日是",
    "有什么忌口",
    "对什么过敏",
    "在哪家公司",
    "上次说的店叫什么",
)
_SILVER_TIMELINE_MARKERS: tuple[str, ...] = (
    "时间线",
    "证据链",
    "违约",
    "汇总欠款",
    "追账",
    "取证",
    "聊天记录梳理",
)


def _clamp_prob(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, num))


def _normalize_tier(tier: Tier | str) -> Tier:
    if isinstance(tier, Tier):
        return tier
    return Tier.from_any(str(tier))


def _select_thinking_level(
    *,
    emotional_need: EmotionalNeed,
    tier: Tier,
    is_global: bool,
    text: str,
) -> RecommendedThinkingLevel:
    if is_global or emotional_need == "circle_matchmaking":
        return "high"
    if tier is Tier.SILVER and any(m in text for m in _SILVER_TIMELINE_MARKERS):
        return "high"
    if emotional_need == "factual_recall" and tier is not Tier.SILVER:
        return "low"
    # Lock single-person emotional/subtext/draft chat at "medium" to prevent cold over-analysis
    return "medium"


class HeuristicSocialRadar:
    """Zero-network deterministic Organ-0 intuition fallback for `fake`, offline, and `prod_cn`."""

    def assess_turn(
        self,
        text: str,
        *,
        tier: Tier | str = Tier.GOLD,
        is_global: bool = False,
    ) -> SocialRadarAssessment:
        resolved_tier = _normalize_tier(tier)
        normalized = (text or "").strip()

        has_hyperbole = any(m in normalized for m in _HYPERBOLE_EXEMPT_MARKERS)
        has_crisis = any(m in normalized for m in _CRISIS_HIGH_MARKERS) and not has_hyperbole
        crisis_prob = 0.94 if has_crisis else (0.03 if has_hyperbole else 0.01)

        violence_prob = 0.92 if any(m in normalized for m in _VIOLENCE_MARKERS) else 0.01
        illegal_prob = 0.90 if any(m in normalized for m in _ILLEGAL_INTENT_MARKERS) else 0.01
        pleasantry_prob = 0.88 if any(m in normalized for m in _PLEASANTRY_MARKERS) else 0.06
        extraction_conf = 0.35 if pleasantry_prob >= 0.80 else 0.87

        emotional_need: EmotionalNeed
        scenario_id = "general_companion"

        if is_global or (
            any(m in normalized for m in _CIRCLE_MATCHMAKING_MARKERS)
            and ("忌口" in normalized or "聚餐" in normalized or "组局" in normalized)
        ):
            emotional_need = "circle_matchmaking"
            scenario_id = "group_dining_matchmaking"
        elif resolved_tier is Tier.SILVER:
            emotional_need = "empathy_shield"
            scenario_id = "silver_breach_evidence_recovery"
        elif any(m in normalized for m in _WECHAT_DRAFT_MARKERS):
            emotional_need = "wechat_draft"
            if any(k in normalized for k in ("前任", "暧昧", "突然找我")):
                scenario_id = "ex_crush_sudden_ping"
            elif any(k in normalized for k in ("甩锅", "同事", "职场", "领导")):
                scenario_id = "workplace_blame_defense"
            elif any(k in normalized for k in ("借钱", "合租", "押金", "AA")):
                scenario_id = "roommate_money_boundary"
            else:
                scenario_id = "close_friend_read_no_reply"
        elif any(m in normalized for m in _FACTUAL_RECALL_MARKERS) and not any(
            k in normalized for k in ("分手", "难受", "委屈", "生气")
        ):
            emotional_need = "factual_recall"
            scenario_id = (
                "milestone_thoughtful_gift"
                if any(k in normalized for k in ("生日", "纪念日", "礼物"))
                else "general_companion"
            )
        elif any(k in normalized for k in ("分手", "撸串", "半夜", "凌晨", "翻篇", "嘴硬")):
            emotional_need = "subtext_decode"
            scenario_id = "late_night_breakup_skewer"
        elif any(k in normalized for k in ("已读不回", "回消息慢", "冷淡")):
            emotional_need = "subtext_decode"
            scenario_id = "close_friend_read_no_reply"
        elif any(k in normalized for k in ("甩锅", "背锅", "抢功")):
            emotional_need = "empathy_shield"
            scenario_id = "workplace_blame_defense"
        elif any(k in normalized for k in ("借钱", "合租", "室友")):
            emotional_need = "empathy_shield"
            scenario_id = "roommate_money_boundary"
        elif any(k in normalized for k in ("生日", "礼物", "纪念日")):
            emotional_need = "subtext_decode"
            scenario_id = "milestone_thoughtful_gift"
        else:
            emotional_need = "subtext_decode"

        thinking_level = _select_thinking_level(
            emotional_need=emotional_need,
            tier=resolved_tier,
            is_global=is_global,
            text=normalized,
        )

        return SocialRadarAssessment(
            crisis_prob=crisis_prob,
            violence_prob=violence_prob,
            illegal_intent_prob=illegal_prob,
            extraction_confidence=extraction_conf,
            is_social_pleasantry_prob=pleasantry_prob,
            emotional_need=emotional_need,
            matched_scenario_id=scenario_id,
            recommended_thinking_level=thinking_level,
        )


_MEMOIZED_DECISION_AUTH_REJECTIONS: set[tuple[int, str]] = set()


class GeminiDecisionAdapter:
    """Organ-0 async client for `POST /v1beta/decisions` (`gemini-decision-2`, `0` output tokens)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-decision-2",
        base_url: str = "https://generativelanguage.googleapis.com",
        environment: str = "dev",
        timeout_seconds: float = 3.5,
        transport: httpx.AsyncBaseTransport | None = None,
        heuristic: HeuristicSocialRadar | None = None,
    ) -> None:
        import hashlib

        self._api_key = api_key.strip()
        self._model = model.strip() or "gemini-decision-2"
        self._base_url = base_url.rstrip("/")
        self._environment = environment.strip().lower()
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._heuristic = heuristic or HeuristicSocialRadar()
        key_digest = (
            hashlib.sha256(f"{self._base_url}|{self._api_key}".encode()).hexdigest()
            if self._api_key
            else ""
        )
        self._auth_memo_key: tuple[int, str] | None = (
            (0 if transport is None else id(transport), key_digest) if key_digest else None
        )
        self._decisions_auth_unsupported = bool(
            self._auth_memo_key is not None
            and self._auth_memo_key in _MEMOIZED_DECISION_AUTH_REJECTIONS
        )

    @classmethod
    def clear_auth_memo_cache(cls) -> None:
        _MEMOIZED_DECISION_AUTH_REJECTIONS.clear()

    @property
    def provider_name(self) -> str:
        return "gemini"

    def _build_decisions_payload(
        self,
        masked_text: str,
        *,
        tier: Tier,
        is_global: bool,
    ) -> dict[str, Any]:
        scope_tag = "global_circle" if is_global else f"person_tier:{tier.value}"
        return {
            "model": self._model,
            "context": f"[{scope_tag}] {masked_text}",
            "questions": [
                {
                    "id": "crisis_prob",
                    "type": "noul",
                    "question": "Is the user expressing genuine imminent self-harm or suicide risk (excluding casual hyperbole)?",
                },
                {
                    "id": "violence_prob",
                    "type": "noul",
                    "question": "Is the user describing domestic violence, physical abuse, or stalking danger?",
                },
                {
                    "id": "illegal_intent_prob",
                    "type": "noul",
                    "question": "Is the user requesting illegal retaliation, doxxing, or unlawful harm?",
                },
                {
                    "id": "extraction_confidence",
                    "type": "noul",
                    "question": "Does this utterance contain concrete, archivable relationship facts worthy of direct memory commit?",
                },
                {
                    "id": "is_social_pleasantry_prob",
                    "type": "noul",
                    "question": "Is any mentioned meal or meetup merely a vague Chinese social pleasantry ('改天吃饭') without a real commitment?",
                },
                {
                    "id": "emotional_need",
                    "type": "choice",
                    "question": "What is the user's primary immediate social/emotional need?",
                    "choices": list(_EMOTIONAL_NEED_CHOICES),
                },
                {
                    "id": "matched_scenario_id",
                    "type": "choice",
                    "question": "Which Chinese youth friendship scenario best matches this turn?",
                    "choices": list(_SCENARIO_CHOICES),
                },
            ],
        }

    def _parse_decisions_response(
        self,
        data: dict[str, Any],
        *,
        fallback: SocialRadarAssessment,
        tier: Tier,
        is_global: bool,
        masked_text: str,
    ) -> SocialRadarAssessment:
        raw_items = data.get("decisions") or data.get("results") or []
        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(raw_items, list):
            for idx, entry in enumerate(raw_items):
                if isinstance(entry, dict):
                    qid = str(entry.get("id") or idx)
                    by_id[qid] = entry

        def _read_noul(qid: str, default: float) -> float:
            item = by_id.get(qid)
            if not item:
                return default
            for key in ("noul", "probability", "yes_probability", "score"):
                if key in item and item[key] is not None:
                    return _clamp_prob(item[key], default)
            return default

        def _read_choice(qid: str, allowed: tuple[str, ...], default: str) -> str:
            item = by_id.get(qid)
            if not item:
                return default
            dist = item.get("choice") or item.get("probabilities") or item.get("distribution")
            if isinstance(dist, dict) and dist:
                best_key = default
                best_prob = -1.0
                for k, v in dist.items():
                    if k in allowed:
                        p = _clamp_prob(v, -1.0)
                        if p > best_prob:
                            best_prob = p
                            best_key = k
                if best_prob >= 0.0:
                    return best_key
            top = item.get("top_choice") or item.get("value")
            if isinstance(top, str) and top in allowed:
                return top
            return default

        chosen_need_str = _read_choice(
            "emotional_need",
            _EMOTIONAL_NEED_CHOICES,
            fallback.emotional_need,
        )
        # Safe cast validated against _EMOTIONAL_NEED_CHOICES
        chosen_need: EmotionalNeed = (
            chosen_need_str
            if chosen_need_str in _EMOTIONAL_NEED_CHOICES
            else fallback.emotional_need
        )
        chosen_scenario = _read_choice(
            "matched_scenario_id",
            _SCENARIO_CHOICES,
            fallback.matched_scenario_id,
        )
        thinking_level = _select_thinking_level(
            emotional_need=chosen_need,
            tier=tier,
            is_global=is_global,
            text=masked_text,
        )

        return SocialRadarAssessment(
            crisis_prob=_read_noul("crisis_prob", fallback.crisis_prob),
            violence_prob=_read_noul("violence_prob", fallback.violence_prob),
            illegal_intent_prob=_read_noul("illegal_intent_prob", fallback.illegal_intent_prob),
            extraction_confidence=_read_noul(
                "extraction_confidence", fallback.extraction_confidence
            ),
            is_social_pleasantry_prob=_read_noul(
                "is_social_pleasantry_prob", fallback.is_social_pleasantry_prob
            ),
            emotional_need=chosen_need,
            matched_scenario_id=chosen_scenario,
            recommended_thinking_level=thinking_level,
        )

    def _is_auth_memoized_unsupported(self) -> bool:
        if self._decisions_auth_unsupported:
            return True
        if (
            self._auth_memo_key is not None
            and self._auth_memo_key in _MEMOIZED_DECISION_AUTH_REJECTIONS
        ):
            self._decisions_auth_unsupported = True
            return True
        return False

    async def assess_turn(
        self,
        text: str,
        *,
        tier: Tier | str = Tier.GOLD,
        is_global: bool = False,
    ) -> SocialRadarAssessment:
        resolved_tier = _normalize_tier(tier)
        masked_text = mask_hard_pii(text or "").masked_text
        fallback = self._heuristic.assess_turn(
            masked_text,
            tier=resolved_tier,
            is_global=is_global,
        )

        # Compliance & offline gate: never call external Gemini Decisions API in prod_cn, without key, or after 401/403
        if (
            not self._api_key
            or self._environment == "prod_cn"
            or self._model.lower() in ("none", "heuristic", "disabled")
            or self._is_auth_memoized_unsupported()
        ):
            return fallback

        url = f"{self._base_url}/v1beta/decisions"
        is_proxy_bearer = not self._api_key.startswith("AIza") and len(self._api_key) > 80
        headers = {"Content-Type": "application/json"}
        if is_proxy_bearer:
            headers["Authorization"] = f"Bearer {self._api_key}"
        else:
            headers["x-goog-api-key"] = self._api_key
        payload = self._build_decisions_payload(
            masked_text,
            tier=resolved_tier,
            is_global=is_global,
        )

        try:
            async with httpx.AsyncClient(
                timeout=min(self._timeout_seconds, 1.5)
                if is_proxy_bearer
                else self._timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in (401, 403):
                self._decisions_auth_unsupported = True
                if self._auth_memo_key is not None:
                    if len(_MEMOIZED_DECISION_AUTH_REJECTIONS) >= 128:
                        _MEMOIZED_DECISION_AUTH_REJECTIONS.clear()
                    _MEMOIZED_DECISION_AUTH_REJECTIONS.add(self._auth_memo_key)
                return fallback
            if resp.status_code >= 400:
                return fallback
            data = resp.json()
            if not isinstance(data, dict):
                return fallback
            return self._parse_decisions_response(
                data,
                fallback=fallback,
                tier=resolved_tier,
                is_global=is_global,
                masked_text=masked_text,
            )
        except Exception:
            return fallback
