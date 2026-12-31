"""FastAPI Dependency Injection container & common security/header extractors."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mindweave.core.clock import Clock, SystemClock
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.db import DatabaseManager
from mindweave.core.errors import (
    BadRequestError,
    ForbiddenError,
    ReauthRequiredError,
    UnauthorizedError,
    ValidationFailedError,
)
from mindweave.core.idempotency import IdempotencyService
from mindweave.core.orm import ConsentRow, ConsumedReauthJtiRow, UserKeyRow, UserRow
from mindweave.core.ratelimit import (
    QuotaService,
    TokenBucketRateLimiter,
    anonymize_rate_limit_subject,
)
from mindweave.core.security import TokenClaims, TokenService
from mindweave.core.storage import LocalEncryptedBlobStore, ObjectStoragePort
from mindweave.shared.enums import ConsentKind
from mindweave.shared.events import EventBus
from mindweave.shared.scopes import UserScope

_bearer_scheme = HTTPBearer(auto_error=False)


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _assert_user_active_and_not_revoked(
    sys_sess: AsyncSession,
    *,
    user_id: UUID,
    issued_at: datetime,
    revoked_message: str,
) -> None:
    row = (
        await sys_sess.execute(
            select(UserRow.status, UserRow.tokens_valid_after).where(
                UserRow.id == user_id,
                UserRow.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if row is None or row[0] != "active":
        raise UnauthorizedError("Account is inactive or has been deleted")
    tokens_valid_after: datetime | None = row[1]
    if tokens_valid_after is not None and _normalize_utc(issued_at) < _normalize_utc(
        tokens_valid_after
    ):
        raise UnauthorizedError(revoked_message, error_code="token_revoked")


async def _claim_reauth_jti_once(
    sys_sess: AsyncSession,
    *,
    jti: UUID,
    user_id: UUID,
    consumed_at: datetime,
    expires_at: datetime,
) -> bool:
    """Atomically record a step-up reauth JTI as consumed; returns False if already used."""
    conn = await sys_sess.connection()
    dialect_name = conn.dialect.name
    values = {
        "jti": jti,
        "user_id": user_id,
        "consumed_at": consumed_at,
        "expires_at": expires_at,
    }
    if dialect_name == "postgresql":
        pg_stmt = (
            pg_insert(ConsumedReauthJtiRow)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[ConsumedReauthJtiRow.jti])
            .returning(ConsumedReauthJtiRow.jti)
        )
        return (await sys_sess.scalar(pg_stmt)) is not None
    if dialect_name == "sqlite":
        sqlite_stmt = (
            sqlite_insert(ConsumedReauthJtiRow)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[ConsumedReauthJtiRow.jti])
            .returning(ConsumedReauthJtiRow.jti)
        )
        return (await sys_sess.scalar(sqlite_stmt)) is not None

    try:
        async with sys_sess.begin_nested():
            sys_sess.add(ConsumedReauthJtiRow(**values))
            await sys_sess.flush()
        return True
    except IntegrityError:
        return False


@dataclass
class AppContainer:
    """Application-wide service container stored on `app.state.container`."""

    settings: Settings
    db: DatabaseManager
    clock: Clock
    cipher: EnvelopeCipher
    tokens: TokenService
    storage: ObjectStoragePort
    idempotency: IdempotencyService
    rate_limiter: TokenBucketRateLimiter
    quotas: QuotaService
    events: EventBus
    # Optional lazy/extensible slots populated during app wiring (e.g. gateway, worker, push)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def build(cls, settings: Settings, *, clock: Clock | None = None) -> AppContainer:
        clk = clock or SystemClock()
        db = DatabaseManager(
            app_url=settings.app_database_url,
            system_url=settings.system_database_url,
            echo=settings.debug,
        )
        kek = EnvKekProvider(
            kek_hex=settings.kek_hex,
            kek_id=settings.kek_id,
            kek_keyring=settings.kek_keyring,
        )
        cipher = EnvelopeCipher(
            kek,
            cache_ttl_seconds=settings.dek_cache_ttl_seconds,
            cache_max_entries=settings.dek_cache_max_entries,
        )
        tokens = TokenService(
            secret=settings.jwt_secret,
            issuer=settings.jwt_issuer,
            access_ttl_seconds=settings.access_token_ttl_seconds,
            reauth_ttl_seconds=settings.reauth_token_ttl_seconds,
        )
        storage: ObjectStoragePort
        if settings.blob_storage_backend == "s3":
            from mindweave.core.storage import S3EncryptedBlobStore

            storage = S3EncryptedBlobStore(
                bucket=settings.s3_bucket,
                endpoint_url=settings.s3_endpoint_url,
                region=settings.s3_region,
                access_key_id=settings.s3_access_key_id,
                secret_access_key=settings.s3_secret_access_key,
                cipher=cipher,
                key_prefix=settings.s3_key_prefix,
                session_token=settings.s3_session_token,
                addressing_style=settings.s3_addressing_style,
            )
        else:
            storage = LocalEncryptedBlobStore(settings.blob_storage_dir, cipher)
        idempotency = IdempotencyService(clk, cipher=cipher)
        rate_limiter = TokenBucketRateLimiter()
        quotas = QuotaService(
            clk,
            daily_chat_quota=settings.daily_chat_quota,
            daily_voice_minutes_quota=settings.daily_voice_minutes_quota,
        )
        events = EventBus()
        return cls(
            settings=settings,
            db=db,
            clock=clk,
            cipher=cipher,
            tokens=tokens,
            storage=storage,
            idempotency=idempotency,
            rate_limiter=rate_limiter,
            quotas=quotas,
            events=events,
        )

    async def load_user_dek(self, session: AsyncSession, scope: UserScope) -> bytes:
        key_row = await session.get(UserKeyRow, scope.user_id)
        if key_row is None:
            raise UnauthorizedError("User encryption key not provisioned")
        return self.cipher.load_dek(
            user_id=scope.user_id,
            wrapped_dek=key_row.wrapped_dek,
            kek_id=key_row.kek_id,
            destroyed_at=key_row.destroyed_at,
        )


def get_container(request: Request) -> AppContainer:
    container: AppContainer | None = getattr(request.app.state, "container", None)
    if container is None:
        raise RuntimeError("AppContainer not initialized on app.state")
    return container


async def get_current_user_scope(
    container: AppContainer = Depends(get_container),
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> UserScope:
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise UnauthorizedError("Missing Bearer authentication token")
    claims = container.tokens.verify_access_token(creds.credentials, now=container.clock.now())
    async with container.db.system_session() as sys_sess:
        await _assert_user_active_and_not_revoked(
            sys_sess,
            user_id=claims.user_id,
            issued_at=claims.issued_at,
            revoked_message="Authentication token has been revoked",
        )
    return UserScope(user_id=claims.user_id)


async def get_media_user_scope(
    request: Request,
    container: AppContainer = Depends(get_container),
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    uid: str | None = Query(default=None),
    exp: int | None = Query(default=None),
    sig: str | None = Query(default=None),
) -> UserScope:
    """Authenticate media reads via Bearer JWT OR short-lived HMAC-signed URL (`uid`, `exp`, `sig`)."""
    if creds is not None and creds.scheme.lower() == "bearer" and creds.credentials:
        return await get_current_user_scope(container=container, creds=creds)
    if uid is not None and exp is not None and sig is not None:
        raw_iat = request.query_params.get("iat")
        iat_val: int | None = None
        if raw_iat is not None:
            try:
                iat_val = int(raw_iat)
            except ValueError as exc:
                raise UnauthorizedError("Invalid media URL timestamp") from exc
        user_id, issued_at = container.tokens.verify_media_ticket(
            path=request.url.path,
            uid=uid,
            exp=exp,
            sig=sig,
            iat=iat_val,
            now=container.clock.now(),
        )
        async with container.db.system_session() as sys_sess:
            await _assert_user_active_and_not_revoked(
                sys_sess,
                user_id=user_id,
                issued_at=issued_at,
                revoked_message="Signed media URL has been revoked",
            )
        return UserScope(user_id=user_id)
    raise UnauthorizedError("Missing Bearer authentication token or signed media ticket")


async def consume_step_up_reauth_token(
    container: AppContainer,
    *,
    scope: UserScope,
    reauth_token: str,
) -> TokenClaims:
    """Verify a step-up reauth JWT against revocation watermark and atomically consume its JTI."""
    now = container.clock.now()
    claims = container.tokens.verify_reauth_token(
        reauth_token,
        expected_user_id=scope.user_id,
        now=now,
    )
    async with container.db.system_session() as sys_sess:
        await _assert_user_active_and_not_revoked(
            sys_sess,
            user_id=scope.user_id,
            issued_at=claims.issued_at,
            revoked_message="Step-up re-authentication token has been revoked",
        )
        claimed = await _claim_reauth_jti_once(
            sys_sess,
            jti=claims.jti,
            user_id=scope.user_id,
            consumed_at=now,
            expires_at=claims.expires_at,
        )
        if not claimed:
            raise ReauthRequiredError(
                "Step-up re-authentication token has already been used; please re-authenticate"
            )
    return claims


async def require_step_up_reauth(
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
    x_reauth_token: str | None = Header(default=None, alias="X-Reauth-Token"),
) -> UserScope:
    if not x_reauth_token:
        raise ReauthRequiredError("X-Reauth-Token header is required for this sensitive operation")
    await consume_step_up_reauth_token(
        container,
        scope=scope,
        reauth_token=x_reauth_token,
    )
    return scope


def require_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError("Idempotency-Key header is required for mutating requests")
    cleaned = idempotency_key.strip()
    if len(cleaned) > 128 or "\x00" in cleaned:
        raise ValidationFailedError("Idempotency-Key must be 1..128 valid characters")
    return cleaned


def parse_if_match_version(
    if_match: str | None = Header(default=None, alias="If-Match"),
) -> int | None:
    if if_match is None or not if_match.strip():
        return None
    raw = if_match.strip().removeprefix("W/").strip('"').strip()
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationFailedError("If-Match header must be a positive integer version")
    return int(raw)


def parse_uuid_param(value: str, *, field_name: str = "id") -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise ValidationFailedError(f"Invalid UUID for {field_name}") from exc


def _resolve_proxy_settings(request: Request) -> tuple[bool, int]:
    scope = getattr(request, "scope", None)
    app = scope.get("app") if isinstance(scope, dict) else None
    container = getattr(getattr(app, "state", None), "container", None) if app is not None else None
    settings = getattr(container, "settings", None) if container is not None else None
    if settings is not None:
        return bool(getattr(settings, "trust_proxy_headers", False)), max(
            1, int(getattr(settings, "trusted_proxy_hops", 1))
        )
    return False, 1


def extract_client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool | None = None,
    trusted_proxy_hops: int | None = None,
) -> str | None:
    """Extract real client IP safely behind reverse proxies (Cloud Run GFE / ALB / Nginx).

    Honors `Settings.trust_proxy_headers` and `Settings.trusted_proxy_hops`. When proxy headers
    are untrusted, returns the direct peer socket address. When `X-Forwarded-For` is present
    but malformed, falls back directly to peer socket address instead of trusting `X-Real-IP`.
    """
    peer_ip = request.client.host if request.client is not None else None
    cfg_trust, cfg_hops = _resolve_proxy_settings(request)
    effective_trust = cfg_trust if trust_proxy_headers is None else bool(trust_proxy_headers)
    if not effective_trust:
        return peer_ip

    if "x-forwarded-for" in request.headers:
        raw_xff = request.headers.get("x-forwarded-for", "").strip()
        parts = [p.strip() for p in raw_xff.split(",") if p.strip()]
        if parts:
            hops = max(1, int(cfg_hops if trusted_proxy_hops is None else trusted_proxy_hops))
            idx = max(0, len(parts) - hops)
            candidate = parts[idx]
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                return peer_ip
        return peer_ip

    raw_xri = request.headers.get("x-real-ip", "").strip()
    if raw_xri:
        try:
            return str(ipaddress.ip_address(raw_xri))
        except ValueError:
            return peer_ip
    return peer_ip


async def has_ai_processing_consent(
    session: AsyncSession,
    scope: UserScope,
) -> bool:
    """Return True iff the user's latest `ai_processing` consent is actively granted (PIPL Art. 14/15)."""
    latest = await session.scalar(
        select(ConsentRow)
        .where(
            ConsentRow.user_id == scope.user_id,
            ConsentRow.consent_kind == ConsentKind.AI_PROCESSING.value,
        )
        .order_by(ConsentRow.granted_at.desc(), ConsentRow.id.desc())
        .limit(1)
    )
    return bool(latest is not None and latest.granted and latest.revoked_at is None)


async def require_ai_processing_consent(
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> UserScope:
    """FastAPI dependency blocking AI-invoking routes with 403 `ai_consent_required` unless consented."""
    async with container.db.user_session(scope) as session:
        allowed = await has_ai_processing_consent(session, scope)
    if not allowed:
        raise ForbiddenError(
            "AI processing consent is required before using Cupid or AI extraction. "
            "Enable AI processing via PUT /v1/me/ai-consent.",
            error_code="ai_consent_required",
        )
    return scope


def enforce_route_rate_limit(
    container: AppContainer,
    *,
    bucket: str,
    user_id: UUID,
    client_ip: str | None,
    prod_capacity: int,
    dev_capacity: int,
    window_seconds: float,
    extras_override_key: str | None = None,
) -> None:
    """Enforce per-IP and per-user token-bucket rate limits atomically (MW-124, zero plaintext IP)."""
    is_deployed = container.settings.environment not in ("dev", "test")
    capacity = prod_capacity if is_deployed else dev_capacity
    if extras_override_key and extras_override_key in container.extras:
        capacity = int(container.extras[extras_override_key])
    effective_cap = max(1, capacity)
    window = max(1.0, float(window_seconds))
    ip_digest = anonymize_rate_limit_subject(client_ip or "", container.settings.jwt_secret)
    ip_cap = max(effective_cap * 2, effective_cap)
    ip_key = f"rl:{bucket}:ip:{ip_digest}"
    user_key = f"rl:{bucket}:user:{user_id}"
    if hasattr(container.rate_limiter, "check_many"):
        container.rate_limiter.check_many(
            (
                (ip_key, ip_cap, ip_cap / window),
                (user_key, effective_cap, effective_cap / window),
            )
        )
        return
    container.rate_limiter.check(ip_key, capacity=ip_cap, refill_per_second=ip_cap / window)
    container.rate_limiter.check(
        user_key,
        capacity=effective_cap,
        refill_per_second=effective_cap / window,
    )


def enforce_ip_rate_limit(
    container: AppContainer,
    *,
    bucket: str,
    client_ip: str | None,
    prod_capacity: int,
    dev_capacity: int,
    window_seconds: float,
    extras_override_key: str | None = None,
) -> None:
    """Enforce per-IP token-bucket rate limits on public/unauthenticated routes (zero plaintext IP)."""
    is_deployed = container.settings.environment not in ("dev", "test")
    capacity = prod_capacity if is_deployed else dev_capacity
    if extras_override_key and extras_override_key in container.extras:
        capacity = int(container.extras[extras_override_key])
    effective_cap = max(1, capacity)
    window = max(1.0, float(window_seconds))
    ip_digest = anonymize_rate_limit_subject(client_ip or "", container.settings.jwt_secret)
    container.rate_limiter.check(
        f"rl:{bucket}:ip:{ip_digest}",
        capacity=effective_cap,
        refill_per_second=effective_cap / window,
    )
