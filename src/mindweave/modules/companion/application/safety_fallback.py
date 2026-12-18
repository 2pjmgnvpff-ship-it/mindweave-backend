"""Deterministic SOP v0.2 L1 Safety fallback when no external `SafetyServicePort` is wired.

Delegates directly to the canonical `L1SafetyEngine` and audited crisis templates so
there is a Single Source of Truth across `SafetyService`, `FakeAdapter`, and fallback paths.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.ai.schemas.contracts import SafetyDecision
from mindweave.modules.companion.domain.tier_policy import crisis_card_for_category
from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine
from mindweave.shared.enums import SafetyCategory
from mindweave.shared.scopes import UserScope


class BuiltinSafetyFallback:
    """Audited deterministic L1 `SafetyServicePort` fallback."""

    def __init__(self, l1_engine: L1SafetyEngine | None = None) -> None:
        self._l1 = l1_engine or L1SafetyEngine()

    async def evaluate(
        self,
        *,
        scope: UserScope,
        text: str,
        session: AsyncSession | None = None,
    ) -> SafetyDecision:
        del scope, session
        cleaned = (text or "").strip()
        if not cleaned:
            return SafetyDecision(category=SafetyCategory.NORMAL, trigger_source="l1")

        l1_res = self._l1.evaluate(cleaned)
        card = crisis_card_for_category(l1_res.category)
        is_life_safety = l1_res.category in (
            SafetyCategory.CRISIS,
            SafetyCategory.VIOLENCE_VICTIM,
        )
        return SafetyDecision(
            category=l1_res.category,
            block_normal_reply=is_life_safety,
            crisis_card=card,
            trigger_source="l1",
        )
