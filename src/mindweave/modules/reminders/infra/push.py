"""Push notification provider ports and APNs / Web Push / in-memory test adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from mindweave.core.ids import new_id
from mindweave.core.logging import get_logger
from mindweave.modules.reminders.domain.notification_copy import validate_push_copy_safety
from mindweave.shared.enums import PushPlatform

logger = get_logger(__name__)


class PushDeliveryError(RuntimeError):
    """Raised when an outbound push notification adapter fails transiently or permanently."""


@dataclass(frozen=True, slots=True)
class PushMessage:
    """Outbound privacy-desensitized push envelope dispatched to a single registered device."""

    device_id: UUID
    user_id: UUID
    reminder_id: UUID
    platform: PushPlatform
    push_token: str
    title: str
    body: str
    deeplink_path: str
    scheduled_for: datetime
    lead_day: int


@dataclass(frozen=True, slots=True)
class PushDeliveryReceipt:
    """Provider acknowledgement for an outbound push notification."""

    delivered: bool
    channel: str
    provider_message_id: str | None = None
    failure_reason: str | None = None


class PushProviderPort(Protocol):
    async def send(self, message: PushMessage) -> PushDeliveryReceipt: ...


class APNsLogAdapter:
    """Structured zero-PII APNs log adapter for local/dev/staging until live APNs credentials."""

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        validate_push_copy_safety(message.title, message.body)
        msg_id = f"apns-log-{new_id()}"
        # Never log push_token or any user PII (Invariant I10)!
        logger.info(
            "push.apns.dispatched",
            provider_message_id=msg_id,
            device_id=str(message.device_id),
            reminder_id=str(message.reminder_id),
            lead_day=message.lead_day,
        )
        return PushDeliveryReceipt(
            delivered=True,
            channel=PushPlatform.IOS_APNS.value,
            provider_message_id=msg_id,
        )


class WebPushLogAdapter:
    """Structured zero-PII Web Push VAPID log adapter for local/dev/staging."""

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        validate_push_copy_safety(message.title, message.body)
        msg_id = f"webpush-log-{new_id()}"
        logger.info(
            "push.web_push.dispatched",
            provider_message_id=msg_id,
            device_id=str(message.device_id),
            reminder_id=str(message.reminder_id),
            lead_day=message.lead_day,
        )
        return PushDeliveryReceipt(
            delivered=True,
            channel=PushPlatform.WEB_PUSH.value,
            provider_message_id=msg_id,
        )


class CompositePushDispatcher:
    """Routes outbound push messages to platform-specific `PushProviderPort` adapters."""

    def __init__(
        self,
        *,
        apns: PushProviderPort | None = None,
        web_push: PushProviderPort | None = None,
    ) -> None:
        self._apns: PushProviderPort = apns or APNsLogAdapter()
        self._web_push: PushProviderPort = web_push or WebPushLogAdapter()

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        if message.platform is PushPlatform.IOS_APNS:
            return await self._apns.send(message)
        if message.platform is PushPlatform.WEB_PUSH:
            return await self._web_push.send(message)
        raise PushDeliveryError(f"Unsupported push platform {message.platform!r}")


class InMemoryPushRecorder:
    """Deterministic in-memory push capture adapter for unit and integration tests."""

    def __init__(self, *, fail_next: int = 0) -> None:
        self.messages: list[PushMessage] = []
        self._fail_remaining = fail_next

    @property
    def deliveries(self) -> list[PushMessage]:
        return self.messages

    def set_fail_next(self, count: int) -> None:
        self._fail_remaining = max(0, count)

    def clear(self) -> None:
        self.messages.clear()
        self._fail_remaining = 0

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        validate_push_copy_safety(message.title, message.body)
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            raise PushDeliveryError("Simulated transient push provider failure")
        self.messages.append(message)
        return PushDeliveryReceipt(
            delivered=True,
            channel=message.platform.value,
            provider_message_id=f"mem-push-{len(self.messages)}",
        )


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_es256_jwt(
    header: dict[str, object], claims: dict[str, object], private_key_pem: str
) -> str:
    """Sign an ES256 (P-256 ECDSA) JWT for Apple APNs or Web Push VAPID using cryptography."""
    import json

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise PushDeliveryError("Push signing key must be an EC (P-256) private key")
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    c_b64 = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{c_b64}".encode("ascii")
    der_sig = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_int, s_int = decode_dss_signature(der_sig)
    raw_sig = r_int.to_bytes(32, "big") + s_int.to_bytes(32, "big")
    return f"{h_b64}.{c_b64}.{_b64url(raw_sig)}"


class APNsHttp2Adapter:
    """Live Apple APNs HTTP/2 provider adapter using ES256 token-based auth (zero PII logged)."""

    def __init__(
        self,
        *,
        key_id: str,
        team_id: str,
        bundle_id: str,
        private_key_pem: str,
        use_sandbox: bool = False,
        timeout_seconds: float = 10.0,
        transport: object | None = None,
    ) -> None:
        self._key_id = key_id.strip()
        self._team_id = team_id.strip()
        self._bundle_id = bundle_id.strip()
        self._private_key_pem = private_key_pem
        self._host = (
            "https://api.sandbox.push.apple.com" if use_sandbox else "https://api.push.apple.com"
        )
        self._timeout = timeout_seconds
        self._transport = transport

    def build_bearer_token(self, *, issued_at: int | None = None) -> str:
        import time

        iat = int(issued_at if issued_at is not None else time.time())
        return _sign_es256_jwt(
            header={"alg": "ES256", "kid": self._key_id},
            claims={"iss": self._team_id, "iat": iat},
            private_key_pem=self._private_key_pem,
        )

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        import httpx

        validate_push_copy_safety(message.title, message.body)
        jwt_token = self.build_bearer_token()
        url = f"{self._host}/3/device/{message.push_token}"
        payload = {
            "aps": {
                "alert": {"title": message.title, "body": message.body},
                "sound": "default",
            },
            "deeplink": message.deeplink_path,
            "reminderId": str(message.reminder_id),
        }
        headers = {
            "authorization": f"bearer {jwt_token}",
            "apns-topic": self._bundle_id,
            "apns-push-type": "alert",
            "apns-priority": "10",
            "apns-id": str(new_id()),
        }
        client_kwargs: dict[str, object] = {"timeout": self._timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        else:
            client_kwargs["http2"] = True
        async with httpx.AsyncClient(**client_kwargs) as client:  # type: ignore[arg-type]
            resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code == 200:
            apns_id = resp.headers.get("apns-id") or headers["apns-id"]
            logger.info(
                "push.apns.sent",
                provider_message_id=apns_id,
                device_id=str(message.device_id),
                reminder_id=str(message.reminder_id),
            )
            return PushDeliveryReceipt(
                delivered=True,
                channel=PushPlatform.IOS_APNS.value,
                provider_message_id=apns_id,
            )
        raise PushDeliveryError(f"APNs delivery failed with HTTP {resp.status_code}")


class WebPushHttpAdapter:
    """Live Web Push VAPID adapter (RFC 8292) sending desensitized payloads via httpx."""

    def __init__(
        self,
        *,
        vapid_public_key: str,
        vapid_private_key_pem: str,
        vapid_subject: str = "mailto:ops@mindweave.app",
        timeout_seconds: float = 10.0,
        transport: object | None = None,
    ) -> None:
        self._public_key = vapid_public_key.strip()
        self._private_key_pem = vapid_private_key_pem
        self._subject = vapid_subject.strip()
        self._timeout = timeout_seconds
        self._transport = transport

    def build_vapid_authorization(self, *, endpoint: str, now_ts: int | None = None) -> str:
        import time
        from urllib.parse import urlsplit

        parsed = urlsplit(endpoint)
        aud = f"{parsed.scheme}://{parsed.netloc}"
        exp = int(now_ts if now_ts is not None else time.time()) + 3600
        jwt_tok = _sign_es256_jwt(
            header={"typ": "JWT", "alg": "ES256"},
            claims={"aud": aud, "exp": exp, "sub": self._subject},
            private_key_pem=self._private_key_pem,
        )
        return f"vapid t={jwt_tok}, k={self._public_key}"

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        import json

        import httpx

        validate_push_copy_safety(message.title, message.body)
        endpoint = message.push_token.strip()
        if not endpoint.startswith(("https://", "http://")):
            raise PushDeliveryError("Web Push endpoint must be an HTTP(S) URL")
        auth_header = self.build_vapid_authorization(endpoint=endpoint)
        body = json.dumps(
            {
                "title": message.title,
                "body": message.body,
                "deeplink": message.deeplink_path,
                "reminderId": str(message.reminder_id),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Authorization": auth_header,
            "TTL": "3600",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:  # type: ignore[arg-type]
            resp = await client.post(endpoint, content=body, headers=headers)
        if 200 <= resp.status_code < 300:
            msg_id = resp.headers.get("location") or f"webpush-{new_id()}"
            return PushDeliveryReceipt(
                delivered=True,
                channel=PushPlatform.WEB_PUSH.value,
                provider_message_id=msg_id,
            )
        raise PushDeliveryError(f"Web Push delivery failed with HTTP {resp.status_code}")


class UnconfiguredPushAdapter:
    """Honest production adapter returning `delivered=False` when push credentials are unconfigured."""

    def __init__(self, *, channel: str, reason: str) -> None:
        self._channel = channel
        self._reason = reason

    async def send(self, message: PushMessage) -> PushDeliveryReceipt:
        validate_push_copy_safety(message.title, message.body)
        logger.warning(
            "push.provider.unconfigured",
            channel=self._channel,
            reason=self._reason,
            device_id=str(message.device_id),
            reminder_id=str(message.reminder_id),
        )
        return PushDeliveryReceipt(
            delivered=False,
            channel=self._channel,
            provider_message_id=None,
            failure_reason=self._reason,
        )


def build_push_dispatcher(settings: object) -> CompositePushDispatcher:
    """Build CompositePushDispatcher using live APNs/WebPush HTTP adapters when configured.

    In deployed environments (`staging`, `prod`, `prod_cn`), missing provider credentials
    explicitly return `UnconfiguredPushAdapter` (`delivered=False`, honest `failure_reason`)
    rather than faking `delivered=True` via dev log adapters.
    """
    env = str(getattr(settings, "environment", "dev") or "dev").strip().lower()
    is_local_dev = env in ("dev", "test")

    apns_key_id = str(getattr(settings, "apns_key_id", "") or "").strip()
    apns_team_id = str(getattr(settings, "apns_team_id", "") or "").strip()
    apns_pem = str(getattr(settings, "apns_private_key_pem", "") or "").strip()
    apns_adapter: PushProviderPort
    if apns_key_id and apns_team_id and apns_pem:
        apns_adapter = APNsHttp2Adapter(
            key_id=apns_key_id,
            team_id=apns_team_id,
            bundle_id=str(getattr(settings, "apns_bundle_id", "app.mindweave.ios")),
            private_key_pem=apns_pem,
            use_sandbox=bool(getattr(settings, "apns_use_sandbox", True)),
        )
    elif is_local_dev:
        apns_adapter = APNsLogAdapter()
    else:
        apns_adapter = UnconfiguredPushAdapter(
            channel=PushPlatform.IOS_APNS.value,
            reason="apns_not_configured",
        )

    vapid_pub = str(getattr(settings, "web_push_vapid_public_key", "") or "").strip()
    vapid_pem = str(getattr(settings, "web_push_vapid_private_key", "") or "").strip()
    web_push_adapter: PushProviderPort
    if vapid_pub and vapid_pem:
        web_push_adapter = WebPushHttpAdapter(
            vapid_public_key=vapid_pub,
            vapid_private_key_pem=vapid_pem,
            vapid_subject=str(
                getattr(settings, "web_push_vapid_subject", "mailto:ops@mindweave.app")
            ),
        )
    elif is_local_dev:
        web_push_adapter = WebPushLogAdapter()
    else:
        web_push_adapter = UnconfiguredPushAdapter(
            channel=PushPlatform.WEB_PUSH.value,
            reason="web_push_not_configured",
        )
    return CompositePushDispatcher(apns=apns_adapter, web_push=web_push_adapter)
