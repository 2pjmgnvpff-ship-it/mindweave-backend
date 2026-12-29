"""CamelCase request and response DTOs for Identity & Consents endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BeforeValidator, Field

from mindweave.core.dto import CamelModel
from mindweave.modules.identity.domain.models import ConsentRecord, OtpPurpose
from mindweave.shared.enums import ConsentKind
from mindweave.shared.pii import validate_rfc_or_local_email


def _coerce_and_validate_email(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Email must be a string")
    return validate_rfc_or_local_email(value)


def _coerce_optional_email(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _coerce_and_validate_email(value)


ValidatedEmailField = Annotated[
    str,
    BeforeValidator(_coerce_and_validate_email),
    Field(min_length=3, max_length=254, json_schema_extra={"format": "email"}),
]

OptionalValidatedEmailField = Annotated[
    str | None,
    BeforeValidator(_coerce_optional_email),
    Field(default=None, max_length=320, json_schema_extra={"format": "email"}),
]


class AppleAuthRequest(CamelModel):
    identity_token: str = Field(min_length=1, max_length=8192)
    authorization_code: str | None = Field(default=None, max_length=4096)
    display_email: OptionalValidatedEmailField = None


class AuthCapabilitiesResponse(CamelModel):
    """Public auth capabilities exposed by `GET /v1/auth/capabilities` (strictly fail-closed in prod)."""

    dev_quick_login_enabled: bool = False
    email_otp_enabled: bool = True
    apple_sign_in_enabled: bool = False


class AuthTokensResponse(CamelModel):
    user_id: UUID
    is_new_user: bool
    access_token: str
    refresh_token: str
    expires_in: int


class EmailOtpRequest(CamelModel):
    email: ValidatedEmailField
    purpose: OtpPurpose = OtpPurpose.LOGIN


class EmailOtpChallengeResponse(CamelModel):
    challenge_id: UUID
    expires_in: int
    dev_otp_code: str | None = None


class EmailOtpVerifyRequest(CamelModel):
    challenge_id: UUID
    email: ValidatedEmailField
    code: str = Field(min_length=1, max_length=32)


class AppleReauthRequest(CamelModel):
    identity_token: str = Field(min_length=1, max_length=8192)


class ReauthTokenResponse(CamelModel):
    reauth_token: str
    expires_in: int


class RefreshTokenRequest(CamelModel):
    refresh_token: str = Field(min_length=1, max_length=1024)


class RefreshTokensResponse(CamelModel):
    access_token: str
    refresh_token: str
    expires_in: int


class LogoutRequest(CamelModel):
    refresh_token: str | None = Field(default=None, max_length=1024)


class LogoutResponse(CamelModel):
    ok: bool = True


class RecordConsentRequest(CamelModel):
    consent_kind: ConsentKind
    policy_version: str = Field(min_length=1, max_length=32)
    granted: bool = True


class ConsentItemResponse(CamelModel):
    id: UUID
    consent_kind: ConsentKind
    policy_version: str
    granted: bool
    granted_at: datetime
    revoked_at: datetime | None = None

    @classmethod
    def from_domain(cls, record: ConsentRecord) -> ConsentItemResponse:
        return cls(
            id=record.id,
            consent_kind=record.consent_kind,
            policy_version=record.policy_version,
            granted=record.granted,
            granted_at=record.granted_at,
            revoked_at=record.revoked_at,
        )


class ConsentsListResponse(CamelModel):
    items: list[ConsentItemResponse]
