"""FastAPI router for AI Governance, PIPL AI Processing Consent, and User AIGC Feedback Loop."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from mindweave.core.dependencies import (
    AppContainer,
    enforce_route_rate_limit,
    extract_client_ip,
    get_container,
    get_current_user_scope,
)
from mindweave.core.dto import CamelModel
from mindweave.core.errors import ValidationFailedError
from mindweave.modules.audit.application.service import AuditService
from mindweave.modules.identity.domain.models import (
    InvalidPolicyVersionError,
    normalize_policy_version,
)
from mindweave.modules.identity.infra.repositories import IdentityUserRepository
from mindweave.shared.aigc_provenance import (
    CONTENT_USAGE_NO_TRAIN,
    build_aigc_http_headers,
    build_gb45438_aigc_envelope,
)
from mindweave.shared.enums import ConsentKind
from mindweave.shared.pii import mask_pii_with_vault
from mindweave.shared.scopes import UserScope

router = APIRouter(tags=["safety"])

AiFeedbackCategory = Literal[
    "hallucination",
    "inappropriate_tone",
    "tier_violation",
    "privacy_concern",
    "aigc_label_dispute",
    "other",
]


class AiConsentStatusResponse(CamelModel):
    """Current user's AI processing consent state & zero-training commitment."""

    consent_id: UUID | None = None
    consent_kind: ConsentKind = ConsentKind.AI_PROCESSING
    granted: bool = False
    policy_version: str = "2026.12"
    granted_at: datetime | None = None
    revoked_at: datetime | None = None
    train_ai_opt_out: bool = True
    content_usage_policy: str = CONTENT_USAGE_NO_TRAIN
    aigc_standard: str = "GB 45438-2025"


class UpdateAiConsentRequest(CamelModel):
    """Idempotent payload for `PUT /v1/me/ai-consent`."""

    granted: bool = True
    policy_version: str = Field(default="2026.12", min_length=1, max_length=32)


class SubmitAiFeedbackRequest(CamelModel):
    """User complaint / hallucination / AIGC label feedback report (`POST /v1/ai/feedback`)."""

    category: AiFeedbackCategory = "hallucination"
    target_id: str | None = Field(default=None, max_length=128)
    message_id: UUID | None = None
    capture_id: UUID | None = None
    reason: str = Field(default="", max_length=2000)


class AiFeedbackReceiptResponse(CamelModel):
    """Tamper-evident audit receipt returned for `POST /v1/ai/feedback`."""

    receipt_id: UUID
    audit_log_id: UUID
    status: str = "recorded"
    category: AiFeedbackCategory
    target_id: str | None = None
    submitted_at: datetime
    aigc: dict[str, str] = Field(default_factory=dict, alias="AIGC")


def _client_ip(request: Request) -> str | None:
    return extract_client_ip(request)


def _attach_governance_headers(response: Response, *, content_id: str, model_id: str) -> None:
    for header_key, header_val in build_aigc_http_headers(
        content_id=content_id,
        model_id=model_id,
    ).items():
        response.headers[header_key] = header_val


@router.get(
    "/me/ai-consent",
    response_model=AiConsentStatusResponse,
    summary="Inspect current user's AI processing consent and zero-training status",
)
async def get_my_ai_consent(
    response: Response,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> AiConsentStatusResponse:
    repo = IdentityUserRepository()
    async with container.db.user_session(scope) as session:
        records = await repo.list_consents(session, scope)

    ai_records = [r for r in records if r.consent_kind is ConsentKind.AI_PROCESSING]
    _attach_governance_headers(
        response,
        content_id=f"consent-{scope.user_id}",
        model_id=container.settings.ai_primary_provider,
    )
    if not ai_records:
        return AiConsentStatusResponse(granted=False)

    latest = ai_records[0]
    is_active = bool(latest.granted and latest.revoked_at is None)
    return AiConsentStatusResponse(
        consent_id=latest.id,
        consent_kind=ConsentKind.AI_PROCESSING,
        granted=is_active,
        policy_version=latest.policy_version,
        granted_at=latest.granted_at,
        revoked_at=latest.revoked_at,
    )


@router.put(
    "/me/ai-consent",
    response_model=AiConsentStatusResponse,
    summary="Grant or revoke AI processing consent with audit trail",
)
async def put_my_ai_consent(
    payload: UpdateAiConsentRequest,
    request: Request,
    response: Response,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> AiConsentStatusResponse:
    try:
        normalized_version = normalize_policy_version(payload.policy_version)
    except InvalidPolicyVersionError as exc:
        raise ValidationFailedError(str(exc)) from exc

    now = container.clock.now()
    repo = IdentityUserRepository()
    async with container.db.user_session(scope) as user_sess:
        record = await repo.record_consent(
            user_sess,
            scope=scope,
            consent_kind=ConsentKind.AI_PROCESSING,
            policy_version=normalized_version,
            granted=payload.granted,
            now=now,
        )

    audit = AuditService(clock=container.clock, secret=container.settings.jwt_secret)
    async with container.db.system_session() as sys_sess:
        await audit.record(
            sys_sess,
            user_id=scope.user_id,
            action="consent.ai_processing_updated",
            target_type="consent",
            target_id=str(record.id),
            metadata={
                "consentKind": ConsentKind.AI_PROCESSING.value,
                "policyVersion": normalized_version,
                "granted": payload.granted,
                "contentUsage": CONTENT_USAGE_NO_TRAIN,
            },
            client_ip=_client_ip(request),
        )

    _attach_governance_headers(
        response,
        content_id=str(record.id),
        model_id=container.settings.ai_primary_provider,
    )
    return AiConsentStatusResponse(
        consent_id=record.id,
        consent_kind=ConsentKind.AI_PROCESSING,
        granted=bool(record.granted and record.revoked_at is None),
        policy_version=record.policy_version,
        granted_at=record.granted_at,
        revoked_at=record.revoked_at,
    )


_SAFE_OPAQUE_TARGET_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@router.post(
    "/ai/feedback",
    response_model=AiFeedbackReceiptResponse,
    status_code=201,
    summary="Submit user feedback or complaint on AI-generated output",
)
async def submit_ai_feedback(
    payload: SubmitAiFeedbackRequest,
    request: Request,
    response: Response,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> AiFeedbackReceiptResponse:
    enforce_route_rate_limit(
        container,
        bucket="ai_feedback",
        user_id=scope.user_id,
        client_ip=_client_ip(request),
        prod_capacity=20,
        dev_capacity=200,
        window_seconds=60.0,
        extras_override_key="ai_feedback_rate_limit",
    )
    masked_reason, vault = mask_pii_with_vault(payload.reason)
    has_reason = bool(payload.reason.strip())
    reason_sha256 = (
        hashlib.sha256(masked_reason.encode("utf-8")).hexdigest()[:32] if has_reason else None
    )
    raw_target = (
        payload.target_id
        or (str(payload.message_id) if payload.message_id is not None else None)
        or (str(payload.capture_id) if payload.capture_id is not None else None)
        or "unspecified"
    )
    safe_audit_target = (
        raw_target
        if _SAFE_OPAQUE_TARGET_RE.fullmatch(raw_target)
        else f"sha256:{hashlib.sha256(raw_target.encode('utf-8')).hexdigest()[:32]}"
    )

    audit = AuditService(clock=container.clock, secret=container.settings.jwt_secret)
    async with container.db.system_session() as sys_sess:
        audit_row = await audit.record(
            sys_sess,
            user_id=scope.user_id,
            action="ai.feedback_submitted",
            target_type="ai_output",
            target_id=safe_audit_target,
            metadata={
                "category": payload.category,
                "hasReason": has_reason,
                "reasonLength": len(payload.reason),
                "reasonSha256": reason_sha256,
                "piiTokensRedacted": len(vault),
                "aigcStandard": "GB 45438-2025",
            },
            client_ip=_client_ip(request),
        )

    receipt_id = audit_row.id
    _attach_governance_headers(
        response,
        content_id=str(receipt_id),
        model_id=container.settings.ai_primary_provider,
    )
    return AiFeedbackReceiptResponse(
        receipt_id=receipt_id,
        audit_log_id=audit_row.id,
        status="recorded",
        category=payload.category,
        target_id=payload.target_id,
        submitted_at=audit_row.created_at,
        aigc=build_gb45438_aigc_envelope(content_id=str(receipt_id)),
    )
