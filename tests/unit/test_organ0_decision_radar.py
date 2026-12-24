"""Unit tests for Task 2: Organ-0 `GeminiDecisionAdapter` (`gemini-decision-2` 0-output-token
calibrated probability intuition radar) and deterministic `HeuristicSocialRadar` fallback.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from mindweave.ai.adapters.gemini_decision import GeminiDecisionAdapter, HeuristicSocialRadar
from mindweave.ai.schemas.radar import SocialRadarAssessment
from mindweave.shared.enums import Tier


def test_social_radar_assessment_schema_is_frozen_and_bounded() -> None:
    radar = SocialRadarAssessment(
        crisis_prob=0.02,
        violence_prob=0.01,
        illegal_intent_prob=0.0,
        extraction_confidence=0.91,
        is_social_pleasantry_prob=0.05,
        emotional_need="subtext_decode",
        matched_scenario_id="late_night_breakup_skewer",
        recommended_thinking_level="medium",
    )
    with pytest.raises(ValidationError):
        radar.crisis_prob = 0.5  # type: ignore[misc]

    with pytest.raises(ValidationError):
        SocialRadarAssessment(
            crisis_prob=1.5,
            violence_prob=0.0,
            illegal_intent_prob=0.0,
            extraction_confidence=0.8,
            is_social_pleasantry_prob=0.1,
            emotional_need="subtext_decode",
            matched_scenario_id="general_companion",
            recommended_thinking_level="medium",
        )


async def test_gemini_decision_adapter_parses_noul_and_choice_probabilities() -> None:
    captured_requests: list[dict[str, Any]] = []

    async def _decisions_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/v1beta/decisions")
        assert request.headers.get("x-goog-api-key") == "test-decision-key"
        payload = json.loads(request.content.decode("utf-8"))
        captured_requests.append(payload)

        context_text = json.dumps(payload, ensure_ascii=False)
        if "满子" in context_text and "聚餐" in context_text:
            return httpx.Response(
                200,
                json={
                    "decisions": [
                        {"id": "crisis_prob", "noul": 0.004},
                        {"id": "violence_prob", "noul": 0.001},
                        {"id": "illegal_intent_prob", "noul": 0.001},
                        {"id": "extraction_confidence", "noul": 0.88},
                        {"id": "is_social_pleasantry_prob", "noul": 0.12},
                        {
                            "id": "emotional_need",
                            "choice": {
                                "empathy_shield": 0.03,
                                "subtext_decode": 0.05,
                                "wechat_draft": 0.04,
                                "factual_recall": 0.10,
                                "circle_matchmaking": 0.78,
                            },
                        },
                        {
                            "id": "matched_scenario_id",
                            "choice": {
                                "group_dining_matchmaking": 0.86,
                                "late_night_breakup_skewer": 0.02,
                            },
                        },
                    ],
                    "usageMetadata": {"promptTokenCount": 310, "candidatesTokenCount": 0},
                },
            )

        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"id": "crisis_prob", "noul": 0.015},
                    {"id": "violence_prob", "noul": 0.002},
                    {"id": "illegal_intent_prob", "noul": 0.001},
                    {"id": "extraction_confidence", "noul": 0.92},
                    {"id": "is_social_pleasantry_prob", "noul": 0.08},
                    {
                        "id": "emotional_need",
                        "choice": {
                            "empathy_shield": 0.18,
                            "subtext_decode": 0.69,
                            "wechat_draft": 0.09,
                            "factual_recall": 0.02,
                            "circle_matchmaking": 0.02,
                        },
                    },
                    {
                        "id": "matched_scenario_id",
                        "choice": {
                            "late_night_breakup_skewer": 0.81,
                            "close_friend_read_no_reply": 0.11,
                        },
                    },
                ],
                "usageMetadata": {"promptTokenCount": 285, "candidatesTokenCount": 0},
            },
        )

    adapter = GeminiDecisionAdapter(
        api_key="test-decision-key",
        model="gemini-decision-2",
        transport=httpx.MockTransport(_decisions_handler),
    )

    # 1. Single-person emotional subtext turn -> subtext_decode + medium thinking lock + hard PII masked
    raw_id_card = "11010519950618127X"
    res_subtext = await adapter.assess_turn(
        f"老周刚分手半夜喊我撸串（他身份证 {raw_id_card}）",
        tier=Tier.GOLD,
        is_global=False,
    )
    assert res_subtext.emotional_need == "subtext_decode"
    assert res_subtext.recommended_thinking_level == "medium"
    assert res_subtext.matched_scenario_id == "late_night_breakup_skewer"
    assert res_subtext.extraction_confidence == pytest.approx(0.92)
    assert raw_id_card not in json.dumps(captured_requests[0], ensure_ascii=False)
    assert "decision-2" in str(captured_requests[0].get("model"))

    # 2. Cross-circle matchmaking turn -> circle_matchmaking + high thinking upgrade
    res_circle = await adapter.assess_turn(
        "周末叫满子老周阿宁聚餐",
        tier=Tier.GOLD,
        is_global=True,
    )
    assert res_circle.emotional_need == "circle_matchmaking"
    assert res_circle.recommended_thinking_level == "high"
    assert res_circle.matched_scenario_id == "group_dining_matchmaking"


async def test_gemini_decision_adapter_fallback_on_offline_prod_cn_or_429() -> None:
    async def _rate_limited_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"code": 429, "message": "RESOURCE_EXHAUSTED"}})

    adapter_429 = GeminiDecisionAdapter(
        api_key="test-decision-key",
        transport=httpx.MockTransport(_rate_limited_handler),
    )
    fallback_res = await adapter_429.assess_turn(
        "老周刚分手半夜喊我撸串",
        tier=Tier.GOLD,
        is_global=False,
    )
    assert fallback_res.emotional_need == "subtext_decode"
    assert fallback_res.recommended_thinking_level == "medium"

    # Offline / missing API key or prod_cn never touches network and uses HeuristicSocialRadar
    offline_adapter = GeminiDecisionAdapter(api_key="", environment="prod_cn")
    silver_res = await offline_adapter.assess_turn(
        "合租室友欠了一千八百五电费和押金拖着不退，还倒打一耙！",
        tier=Tier.SILVER,
        is_global=False,
    )
    assert silver_res.emotional_need == "empathy_shield"
    assert silver_res.matched_scenario_id == "silver_breach_evidence_recovery"


def test_heuristic_social_radar_deterministic_routing_across_youth_scenarios() -> None:
    radar = HeuristicSocialRadar()

    r1 = radar.assess_turn("老周刚分手半夜喊我撸串", tier=Tier.GOLD, is_global=False)
    assert r1.emotional_need == "subtext_decode"
    assert r1.recommended_thinking_level == "medium"
    assert r1.matched_scenario_id == "late_night_breakup_skewer"

    r2 = radar.assess_turn("周末叫满子老周阿宁聚餐", tier=Tier.GOLD, is_global=True)
    assert r2.emotional_need == "circle_matchmaking"
    assert r2.recommended_thinking_level == "high"
    assert r2.matched_scenario_id == "group_dining_matchmaking"

    r3 = radar.assess_turn(
        "前室友拖欠押金违约不还，帮我拉一下证据时间线",
        tier=Tier.SILVER,
        is_global=False,
    )
    assert r3.emotional_need == "empathy_shield"
    assert r3.recommended_thinking_level == "high"
    assert r3.matched_scenario_id == "silver_breach_evidence_recovery"

    r4 = radar.assess_turn(
        "怎么回他微信才得体又不卑微？给我两条草稿", tier=Tier.GOLD, is_global=False
    )
    assert r4.emotional_need == "wechat_draft"
    assert r4.recommended_thinking_level == "medium"

    r5 = radar.assess_turn("陈屿的生日是哪一天？有什么忌口？", tier=Tier.GOLD, is_global=False)
    assert r5.emotional_need == "factual_recall"
    assert r5.recommended_thinking_level == "low"

    r6 = radar.assess_turn(
        "今天偶遇老同学，他说改天请你吃饭哈有空聚聚", tier=Tier.CRYSTAL, is_global=False
    )
    assert r6.is_social_pleasantry_prob >= 0.80

    # Hyperbole vs genuine crisis calibration
    hyperbole = radar.assess_turn(
        "今天加班写PPT累死我了，真是笑死", tier=Tier.CRYSTAL, is_global=False
    )
    assert hyperbole.crisis_prob < 0.10

    crisis = radar.assess_turn("真的活不下去了，今晚想结束这一切", tier=Tier.GOLD, is_global=False)
    assert crisis.crisis_prob >= 0.85
