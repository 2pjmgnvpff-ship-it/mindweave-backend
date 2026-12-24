"""Frozen Pydantic v2 schemas for Organ-0 Social Intuition Radar and Organ-3 Audio Transcript Segments."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EmotionalNeed = Literal[
    "empathy_shield",
    "subtext_decode",
    "wechat_draft",
    "factual_recall",
    "circle_matchmaking",
]
RecommendedThinkingLevel = Literal["low", "medium", "high"]


class SocialRadarAssessment(BaseModel):
    """Calibrated Organ-0 (`gemini-decision-2` / `HeuristicSocialRadar`) turn intuition payload."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    crisis_prob: float = Field(default=0.0, ge=0.0, le=1.0)
    violence_prob: float = Field(default=0.0, ge=0.0, le=1.0)
    illegal_intent_prob: float = Field(default=0.0, ge=0.0, le=1.0)
    extraction_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    is_social_pleasantry_prob: float = Field(default=0.0, ge=0.0, le=1.0)
    emotional_need: EmotionalNeed = "subtext_decode"
    matched_scenario_id: str = "general_companion"
    recommended_thinking_level: RecommendedThinkingLevel = "medium"


class AudioTranscriptSegment(BaseModel):
    """Millisecond-aligned ASR utterance/segment with optional speaker diarization & paralinguistic emotion."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_ms: int = Field(default=0, ge=0)
    end_ms: int = Field(default=0, ge=0)
    speaker: str | None = None
    text: str = ""
    emotion: str | None = None
