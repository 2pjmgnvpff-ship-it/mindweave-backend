"""Independent Dual-Layer Safety Subsystem (Invariant I5)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mindweave.modules.safety.domain.late_night import (
    SOP_LATE_NIGHT_CARE_MESSAGE,
    LateNightCareDecision,
    LateNightCarePolicy,
)
from mindweave.modules.safety.domain.templates import (
    CRISIS_SELF_HARM_V1,
    DOMESTIC_VIOLENCE_V1,
    AuditedCrisisTemplate,
    HotlineInfo,
    get_crisis_template_for_category,
)

if TYPE_CHECKING:
    from mindweave.modules.safety.application.service import SafetyService
    from mindweave.modules.safety.domain.l1_rules import (
        L1SafetyEngine,
        L1SafetyLexicon,
        L1SafetyResult,
    )

__all__ = [
    "CRISIS_SELF_HARM_V1",
    "DOMESTIC_VIOLENCE_V1",
    "SOP_LATE_NIGHT_CARE_MESSAGE",
    "AuditedCrisisTemplate",
    "HotlineInfo",
    "L1SafetyEngine",
    "L1SafetyLexicon",
    "L1SafetyResult",
    "LateNightCareDecision",
    "LateNightCarePolicy",
    "SafetyService",
    "get_crisis_template_for_category",
]


def __getattr__(name: str) -> Any:
    if name == "SafetyService":
        from mindweave.modules.safety.application.service import SafetyService

        return SafetyService
    if name in ("L1SafetyEngine", "L1SafetyLexicon", "L1SafetyResult"):
        from mindweave.modules.safety.domain import l1_rules

        return getattr(l1_rules, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
