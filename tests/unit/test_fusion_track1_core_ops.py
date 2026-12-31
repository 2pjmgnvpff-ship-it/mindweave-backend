"""Hermetic unit tests for Track 1 Holistic Fusion Core, Crypto, Storage, Push, RateLimit, Worker & Ledger."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError
from starlette.requests import Request

from mindweave.core import crypto as crypto_mod
from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.dependencies import (
    AppContainer,
    enforce_ip_rate_limit,
    enforce_route_rate_limit,
    extract_client_ip,
)
from mindweave.core.errors import RateLimitedError
from mindweave.core.ids import new_id
from mindweave.core.ratelimit import TokenBucketRateLimiter, anonymize_rate_limit_subject
from mindweave.core.storage import (
    BlobStorageError,
    S3EncryptedBlobStore,
    normalize_sigv4_host,
    sign_s3_sigv4_headers,
    validate_content_type,
)
from mindweave.main import create_app
from mindweave.modules.identity.application.service import IdentityService
from mindweave.modules.people.domain.dispute_ledger import (
    DisputeLedgerEntry,
    build_dispute_ledger_export,
    extract_cny_amounts,
)
from mindweave.modules.reminders.api.dto import RegisterDeviceRequest
from mindweave.modules.reminders.infra.push import (
    APNsHttp2Adapter,
    PushDeliveryError,
    PushMessage,
    WebPushHttpAdapter,
    validate_web_push_endpoint,
)
from mindweave.shared.enums import PushPlatform, Tier
from mindweave.workers.__main__ import _resolve_worker_health_port, start_worker_health_server

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_ec_pem() -> str:
    ec_key = ec.generate_private_key(ec.SECP256R1())
    return ec_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def _make_push_message(platform: PushPlatform, token: str) -> PushMessage:
    return PushMessage(
        device_id=new_id(),
        user_id=new_id(),
        reminder_id=new_id(),
        platform=platform,
        push_token=token,
        title="心络",
        body="有 1 条近期日程提醒，点开查看",
        deeplink_path="/reminders",
        scheduled_for=datetime(2026, 12, 31, 8, 0, tzinfo=UTC),
        lead_day=0,
    )


def _make_request(
    *,
    headers: dict[str, str] | None = None,
    client_host: str = "203.0.113.10",
    settings: Settings | None = None,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/v1/test",
        "headers": raw_headers,
        "client": (client_host, 54321),
    }
    if settings is not None:

        class _State:
            container = AppContainer.build(settings)

        class _App:
            state = _State()

        scope["app"] = _App()
    return Request(scope)


# =============================================================================
# 1. Push Adapters (WebPush SSRF & Empty Tickle, APNs Token Validation & JWT Cache, DTO)
# =============================================================================


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://push.example/sub/1",
        "ftp://push.example/sub/1",
        "https://localhost/sub/1",
        "https://127.0.0.1/sub/1",
        "https://[::1]/sub/1",
        "https://[::ffff:127.0.0.1]/sub/1",
        "https://10.0.0.5/sub/1",
        "https://172.16.0.1/sub/1",
        "https://192.168.1.10/sub/1",
        "https://169.254.169.254/latest/meta-data",
        "https://metadata.google.internal/computeMetadata/v1",
        "https://printer.local/sub/1",
        "https://service.internal/sub/1",
        "https://0.0.0.0/sub/1",
        "https://224.0.0.1/sub/1",
        "https://2130706433/sub/1",
        "https://user:pass@push.example/sub/1",
    ],
)
@pytest.mark.asyncio
async def test_webpush_blocks_cleartext_and_ssrf_targets(bad_url: str) -> None:
    pem = _make_ec_pem()
    called = False

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(201)

    wp = WebPushHttpAdapter(
        vapid_public_key="BPubKeyDemo",
        vapid_private_key_pem=pem,
        transport=httpx.MockTransport(_handler),
    )
    with pytest.raises(PushDeliveryError):
        await wp.send(_make_push_message(PushPlatform.WEB_PUSH, bad_url))
    assert called is False


@pytest.mark.asyncio
async def test_webpush_blocks_dns_rebinding_to_private_ip_when_real_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_getaddrinfo(
        _host: str, _port: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(PushDeliveryError, match="non-public IP"):
        validate_web_push_endpoint("https://rebind.attacker.example/push", resolve_dns=True)

    wp = WebPushHttpAdapter(
        vapid_public_key="BPubKeyDemo",
        vapid_private_key_pem=_make_ec_pem(),
        transport=None,
    )
    with pytest.raises(PushDeliveryError, match="non-public IP"):
        await wp.send(
            _make_push_message(PushPlatform.WEB_PUSH, "https://rebind.attacker.example/push")
        )


@pytest.mark.asyncio
async def test_webpush_defaults_to_zero_plaintext_empty_tickle_and_validates_mode() -> None:
    pem = _make_ec_pem()
    captured: list[httpx.Request] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(201, headers={"location": "https://push.example/m/1"})

    wp = WebPushHttpAdapter(
        vapid_public_key="BPubKeyDemo",
        vapid_private_key_pem=pem,
        transport=httpx.MockTransport(_handler),
    )
    rcpt = await wp.send(_make_push_message(PushPlatform.WEB_PUSH, "https://push.example/sub/ok"))
    assert rcpt.delivered is True
    assert captured[0].content == b""
    assert "content-type" not in {k.lower() for k in captured[0].headers}
    assert captured[0].headers["authorization"].startswith("vapid t=")

    with pytest.raises(ValueError, match="Unsupported Web Push payload_encryption_mode"):
        WebPushHttpAdapter(
            vapid_public_key="BPubKeyDemo",
            vapid_private_key_pem=pem,
            payload_encryption_mode="aes128gcm",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_apns_validates_hex_token_and_caches_jwt_45_minutes() -> None:
    pem = _make_ec_pem()
    captured: list[httpx.Request] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, headers={"apns-id": "apns-id-ok"})

    apns = APNsHttp2Adapter(
        key_id="KEY1234567",
        team_id="TEAM123456",
        bundle_id="app.mindweave.ios",
        private_key_pem=pem,
        use_sandbox=False,
        transport=httpx.MockTransport(_handler),
    )

    # Path/query injection and non-hex tokens return failure without making any HTTP request
    for bad_token in (
        "../admin",
        "deadbeef" * 8 + "?foo=bar",
        "deadbeef" * 8 + "/extra",
        "short-token",
        "g" * 64,
    ):
        rcpt = await apns.send(_make_push_message(PushPlatform.IOS_APNS, bad_token))
        assert rcpt.delivered is False
        assert rcpt.failure_reason == "invalid_apns_device_token"
    assert captured == []

    # Valid 64-hex token delivers cleanly
    ok_rcpt = await apns.send(_make_push_message(PushPlatform.IOS_APNS, "deadbeef" * 8))
    assert ok_rcpt.delivered is True
    assert len(captured) == 1
    assert captured[0].url.host == "api.push.apple.com"

    # ES256 provider JWT is cached for 45 minutes (2700s) and refreshed at 2700s
    apns_fresh = APNsHttp2Adapter(
        key_id="KEY1234567",
        team_id="TEAM123456",
        bundle_id="app.mindweave.ios",
        private_key_pem=pem,
    )
    tok_0 = apns_fresh.build_bearer_token(issued_at=1_700_000_000)
    tok_1 = apns_fresh.build_bearer_token(issued_at=1_700_002_699)
    tok_2 = apns_fresh.build_bearer_token(issued_at=1_700_002_700)
    assert tok_0 == tok_1
    assert tok_2 != tok_0


def test_register_device_dto_and_settings_apns_sandbox_default() -> None:
    # Valid devices pass cleanly (preserving existing test token patterns)
    req_ios = RegisterDeviceRequest(
        platform=PushPlatform.IOS_APNS, push_token="apns-secret-token-user-a"
    )
    assert req_ios.push_token == "apns-secret-token-user-a"
    req_web = RegisterDeviceRequest(
        platform=PushPlatform.WEB_PUSH,
        push_token="https://push.example/sub/secret-xyz",
    )
    assert req_web.push_token == "https://push.example/sub/secret-xyz"

    # Injection / SSRF tokens rejected at DTO layer
    with pytest.raises(ValidationError):
        RegisterDeviceRequest(
            platform=PushPlatform.WEB_PUSH, push_token="http://169.254.169.254/latest"
        )
    with pytest.raises(ValidationError):
        RegisterDeviceRequest(platform=PushPlatform.IOS_APNS, push_token="../../3/device/evil")

    # Smart apns_use_sandbox defaults
    dev_s = Settings(_env_file=None, environment="dev")
    assert dev_s.apns_use_sandbox is True
    assert dev_s.trust_proxy_headers is False

    prod_s = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    assert prod_s.apns_use_sandbox is False
    assert prod_s.trust_proxy_headers is True

    prod_override = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        allow_local_blob_storage_in_prod=True,
        apns_use_sandbox=True,
        trust_proxy_headers=False,
    )
    assert prod_override.apns_use_sandbox is True
    assert prod_override.trust_proxy_headers is False


# =============================================================================
# 2. Cloud Run Worker Health Responder
# =============================================================================


@pytest.mark.asyncio
async def test_worker_http_health_server_serves_readyz_and_healthz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MINDWEAVE_WORKER_HEALTH_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    assert _resolve_worker_health_port() is None

    monkeypatch.setenv("PORT", "8080")
    assert _resolve_worker_health_port() == 8080

    monkeypatch.setenv("MINDWEAVE_WORKER_HEALTH_PORT", "9090")
    assert _resolve_worker_health_port() == 9090

    server = await start_worker_health_server(0, host="127.0.0.1")
    try:
        sock = server.sockets[0]
        port = sock.getsockname()[1]

        def _fetch(path: str) -> tuple[int, str]:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as resp:
                    return resp.status, resp.read().decode("utf-8")
            except urllib.error.HTTPError as err:
                return err.code, err.read().decode("utf-8")

        for ok_path in ("/readyz", "/healthz"):
            status, body = await asyncio.to_thread(_fetch, ok_path)
            assert status == 200
            assert json.loads(body) == {"status": "ready", "worker": "ok"}

        status_404, _ = await asyncio.to_thread(_fetch, "/unknown")
        assert status_404 == 404
    finally:
        server.close()
        await server.wait_closed()


# =============================================================================
# 3. Migration 0005 & init_supabase_roles.sql Least-Privilege Contracts
# =============================================================================


def test_migration_0005_and_supabase_roles_sql_security_invariants() -> None:
    mig_src = (
        REPO_ROOT / "migrations" / "versions" / "0005_harden_app_role_privileges.py"
    ).read_text(encoding="utf-8")
    assert "insufficient_privilege OR undefined_object" in mig_src
    downgrade_section = mig_src.split("def downgrade()", 1)[1]
    assert "GRANT SELECT" not in downgrade_section
    assert "TO mindweave_app" not in downgrade_section

    sql = (REPO_ROOT / "scripts" / "init_supabase_roles.sql").read_text(encoding="utf-8")
    norm_sql = re.sub(r"\s+", " ", sql)
    assert "WHEN insufficient_privilege OR undefined_object THEN" in norm_sql
    assert (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mindweave_system;"
        in norm_sql
    )
    assert "ON ALL TABLES IN SCHEMA public TO mindweave_app" not in norm_sql
    assert "ON TABLES TO mindweave_app" not in norm_sql
    assert "REVOKE ALL ON TABLES FROM mindweave_app" in norm_sql
    assert "relrowsecurity" in sql


# =============================================================================
# 4. Crypto Keyring Conflict Check, Zeroize, & DEK-Verified O(1) Blind Index
# =============================================================================


def test_crypto_keyring_conflict_zeroize_and_dek_verified_blind_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P2-1: Conflicting kek_keyring entry for active kek_id raises ValueError
    with pytest.raises(ValueError, match="Conflicting KEK material"):
        EnvKekProvider(
            kek_hex="11" * 32,
            kek_id="kek-v2",
            kek_keyring={"kek-v2": "22" * 32},
        )

    # Secrets are masked in Settings repr
    s = Settings(
        _env_file=None,
        kek_hex="aa" * 32,
        kek_keyring={"kek-old": "bb" * 32},
        jwt_secret="super-secret-jwt-value-over-32-chars!!",
    )
    s_repr = repr(s)
    assert ("aa" * 32) not in s_repr
    assert ("bb" * 32) not in s_repr
    assert "super-secret-jwt-value" not in s_repr

    # KEK-bound DEK cache, zeroize of BOTH dek & blind_subkey, and DEK-verified O(1) cache hit
    kek_v2 = EnvKekProvider(kek_hex="22" * 32, kek_id="kek-v2", kek_keyring={"kek-v1": "11" * 32})
    cipher = EnvelopeCipher(kek_v2)
    uid = new_id()
    wrapped, kid = cipher.generate_wrapped_dek(uid)
    dek = cipher.load_dek(user_id=uid, wrapped_dek=wrapped, kek_id=kid)
    expected_h = cipher.compute_blind_index(
        dek, user_id=uid, domain="person_alias", normalized_value="阿宁"
    )

    # Verify O(1) cache reuse: _derive_blind_subkey is NOT called when DEK matches cached entry
    derive_calls = 0
    orig_derive = crypto_mod._derive_blind_subkey

    def _counting_derive(d: bytes, u: UUID) -> bytes:
        nonlocal derive_calls
        derive_calls += 1
        return orig_derive(d, u)

    monkeypatch.setattr(crypto_mod, "_derive_blind_subkey", _counting_derive)
    cached_h = cipher.compute_user_blind_index(
        user_id=uid, dek=dek, domain="person_alias", normalized_value="阿宁"
    )
    assert cached_h == expected_h
    assert derive_calls == 0

    # P1-2 regression: mismatched DEK for same user_id MUST NOT reuse cached blind_subkey!
    other_dek = b"\x99" * 32
    expected_other_h = orig_derive(other_dek, uid)
    del expected_other_h
    other_h = cipher.compute_user_blind_index(
        user_id=uid, dek=other_dek, domain="person_alias", normalized_value="阿宁"
    )
    assert derive_calls == 1
    assert other_h != expected_h
    assert other_h == EnvelopeCipher.compute_blind_index(
        other_dek, user_id=uid, domain="person_alias", normalized_value="阿宁"
    )

    # Zeroization clears BOTH dek and blind_subkey bytearrays in-place
    cached_entry = cipher._cache[uid]
    assert cached_entry.kek_id == "kek-v2"
    assert any(cached_entry.dek)
    assert any(cached_entry.blind_subkey)
    cipher.evict_user_dek(uid)
    assert all(b == 0 for b in cached_entry.dek)
    assert all(b == 0 for b in cached_entry.blind_subkey)


# =============================================================================
# 5. S3 SigV4 Official Vector, Addressing Style, Pooled Client, XML & Fail-Loud DELETE
# =============================================================================


def test_sigv4_official_aws_vector_host_norm_query_sort_and_session_token() -> None:
    # Official AWS S3 SigV4 GET Object test vector
    # https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
    hdrs = sign_s3_sigv4_headers(
        method="GET",
        host="EXAMPLEBUCKET.S3.AMAZONAWS.COM:443",
        canonical_uri="/test.txt",
        query_params=None,
        body=b"",
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        scheme="https",
        extra_headers={"Range": "bytes=0-9"},
        now_utc=datetime(2013, 5, 24, 0, 0, 0, tzinfo=UTC),
    )
    assert hdrs["host"] == "examplebucket.s3.amazonaws.com"
    assert (
        hdrs["authorization"]
        == "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )

    assert normalize_sigv4_host("Example.COM:80", scheme="http") == "example.com"
    assert normalize_sigv4_host("127.0.0.1:9000", scheme="http") == "127.0.0.1:9000"
    assert normalize_sigv4_host("[::1]:443", scheme="https") == "[::1]"
    assert normalize_sigv4_host("[::1]:9000", scheme="https") == "[::1]:9000"

    # Session token signed and emitted + percent-encoded query key sorting
    tok_hdrs = sign_s3_sigv4_headers(
        method="GET",
        host="s3.example.com",
        canonical_uri="/",
        query_params={"z~k": "1", "z_k": "2", "a b": "3"},
        body=b"",
        access_key_id="ak",
        secret_access_key="sk",
        region="us-east-1",
        session_token="sts-temp-token-123",
        now_utc=datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC),
    )
    assert tok_hdrs["x-amz-security-token"] == "sts-temp-token-123"
    assert "x-amz-security-token" in tok_hdrs["authorization"]


@pytest.mark.asyncio
async def test_s3_addressing_pooled_xml_loop_guard_content_type_and_fail_loud_delete() -> None:
    cipher = EnvelopeCipher(EnvKekProvider(kek_hex="33" * 32, kek_id="k1"))
    uid = new_id()
    dek = b"\x77" * 32

    # Addressing style auto-detection: virtual for OSS/AWS, path for localhost/MinIO/Supabase
    oss = S3EncryptedBlobStore(
        bucket="mw-blobs",
        endpoint_url="https://oss-cn-shanghai.aliyuncs.com",
        region="cn-shanghai",
        access_key_id="ak",
        secret_access_key="sk",
        cipher=cipher,
    )
    assert oss.use_virtual_host is True
    assert oss.effective_host == "mw-blobs.oss-cn-shanghai.aliyuncs.com"

    minio = S3EncryptedBlobStore(
        bucket="mw-blobs",
        endpoint_url="http://127.0.0.1:9000",
        region="us-east-1",
        access_key_id="ak",
        secret_access_key="sk",
        cipher=cipher,
    )
    assert minio.use_virtual_host is False
    assert minio.effective_host == "127.0.0.1:9000"

    supa = S3EncryptedBlobStore(
        bucket="mw-blobs",
        endpoint_url="https://demo.supabase.co/storage/v1/s3",
        region="ap-southeast-1",
        access_key_id="ak",
        secret_access_key="sk",
        cipher=cipher,
    )
    assert supa.use_virtual_host is False

    # Invalid content_type blocked
    with pytest.raises(ValueError, match="control character"):
        validate_content_type("image/png\r\nX-Evil: 1")
    with pytest.raises(ValueError, match="Invalid MIME"):
        validate_content_type("not_a_mime_type")

    # Persistent pooled client + namespace-safe ListObjectsV2 XML + fail-loud DELETE
    deleted_paths: list[str] = []
    fail_delete = False
    repeat_token = False

    def _s3_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            return httpx.Response(200)
        if req.method == "GET" and req.url.params.get("list-type") == "2":
            if repeat_token:
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    f"<Contents><Key>mindweave/{uid}/a.bin</Key></Contents>"
                    "<IsTruncated>true</IsTruncated>"
                    "<NextContinuationToken>stuck-tok</NextContinuationToken>"
                    "</ListBucketResult>"
                )
                return httpx.Response(200, text=xml)
            tok = req.url.params.get("continuation-token")
            if not tok:
                xml = (
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    f"<Contents><Key>mindweave/{uid}/p1.bin</Key></Contents>"
                    "<IsTruncated>true</IsTruncated>"
                    "<NextContinuationToken>page-2</NextContinuationToken>"
                    "</ListBucketResult>"
                )
            else:
                xml = (
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    f"<Contents><Key>mindweave/{uid}/p2.bin</Key></Contents>"
                    "<IsTruncated>false</IsTruncated>"
                    "</ListBucketResult>"
                )
            return httpx.Response(200, text=xml)
        if req.method == "DELETE":
            if fail_delete:
                return httpx.Response(500)
            deleted_paths.append(req.url.path)
            return httpx.Response(204)
        return httpx.Response(404)

    store = S3EncryptedBlobStore(
        bucket="mw-blobs",
        endpoint_url="http://127.0.0.1:9000",
        region="us-east-1",
        access_key_id="ak",
        secret_access_key="sk",
        cipher=cipher,
        session_token="sts-tok",
        transport=httpx.MockTransport(_s3_handler),
    )
    await store.put_encrypted(
        user_id=uid, dek=dek, object_key=f"{uid}/x.bin", plaintext=b"abc", content_type="image/png"
    )
    client_1 = store._client
    assert client_1 is not None and not client_1.is_closed

    count = await store.delete_user_prefix(user_id=uid)
    assert count == 2
    assert store._client is client_1  # Same pooled AsyncClient reused!
    assert len(deleted_paths) == 2

    # Fail loud on DELETE error (never silently ignore failed GDPR/PIPL deletion!)
    fail_delete = True
    with pytest.raises(BlobStorageError, match="DELETE failed with HTTP 500"):
        await store.delete_object(object_key=f"{uid}/x.bin")
    with pytest.raises(BlobStorageError, match="prefix DELETE failed with HTTP 500"):
        await store.delete_user_prefix(user_id=uid)

    # Guard against infinite NextContinuationToken loop
    fail_delete = False
    repeat_token = True
    with pytest.raises(BlobStorageError, match="repeated NextContinuationToken"):
        await store.delete_user_prefix(user_id=uid)

    await store.aclose()
    assert store._client is None
    assert client_1.is_closed


@pytest.mark.asyncio
async def test_app_lifespan_closes_pooled_storage_on_shutdown() -> None:
    s = Settings(
        _env_file=None,
        environment="dev",
        blob_storage_backend="s3",
        s3_bucket="mw-test",
        s3_endpoint_url="http://127.0.0.1:9000",
        s3_access_key_id="ak",
        s3_secret_access_key="sk",
    )
    app = create_app(settings=s)
    storage = app.state.container.storage
    assert isinstance(storage, S3EncryptedBlobStore)
    # Materialize pooled client, then verify FastAPI lifespan shutdown closes it
    pooled = storage._get_client()
    assert not pooled.is_closed
    async with app.router.lifespan_context(app):
        assert not pooled.is_closed
    assert pooled.is_closed


# =============================================================================
# 6. Rate Limiting (O(1) LRU Idle-First Eviction, Keyed HMAC IP, Atomic Check, Proxy Trust)
# =============================================================================


def test_ratelimit_lru_eviction_keyed_hmac_atomic_ip_first_and_proxy_ip_extraction() -> None:
    # 1. Keyed HMAC-SHA256 anonymization
    d1 = anonymize_rate_limit_subject("198.51.100.42", "secret-key-a")
    d2 = anonymize_rate_limit_subject("198.51.100.42", "secret-key-b")
    assert len(d1) == 32
    assert d1 != d2
    assert "198.51.100.42" not in d1

    # 2. O(1) LRU + idle-first eviction preserves hot bucket
    rl = TokenBucketRateLimiter(max_buckets=2)
    rl.check("hot", capacity=5, refill_per_second=0.001)
    rl.check("cold", capacity=5, refill_per_second=0.001)
    rl.check("hot", capacity=5, refill_per_second=0.001)  # Touch "hot" -> "cold" becomes LRU
    rl.check("new", capacity=5, refill_per_second=0.001)
    assert "hot" in rl._buckets
    assert "new" in rl._buckets
    assert "cold" not in rl._buckets

    # 3. Atomic IP+user check avoids burning User B's quota when shared IP bucket is exhausted
    s = Settings(_env_file=None, environment="dev")
    container = AppContainer.build(s)
    user_a, user_b = new_id(), new_id()
    shared_ip = "198.51.100.77"
    # cap=1 -> user_cap=1, ip_cap=2. Burn IP bucket with two distinct users.
    enforce_route_rate_limit(
        container,
        bucket="export",
        user_id=user_a,
        client_ip=shared_ip,
        prod_capacity=1,
        dev_capacity=1,
        window_seconds=60.0,
    )
    enforce_route_rate_limit(
        container,
        bucket="export",
        user_id=new_id(),
        client_ip=shared_ip,
        prod_capacity=1,
        dev_capacity=1,
        window_seconds=60.0,
    )
    # Shared IP is now exhausted; User B is blocked WITHOUT burning User B's personal bucket!
    with pytest.raises(RateLimitedError):
        enforce_route_rate_limit(
            container,
            bucket="export",
            user_id=user_b,
            client_ip=shared_ip,
            prod_capacity=1,
            dev_capacity=1,
            window_seconds=60.0,
        )
    # Switching to another IP lets User B succeed immediately (quota intact!)
    enforce_route_rate_limit(
        container,
        bucket="export",
        user_id=user_b,
        client_ip="198.51.100.88",
        prod_capacity=1,
        dev_capacity=1,
        window_seconds=60.0,
    )
    # Zero plaintext IPs stored in rate limiter memory (route + IP + Identity OTP buckets)
    enforce_ip_rate_limit(
        container,
        bucket="public",
        client_ip="203.0.113.55",
        prod_capacity=5,
        dev_capacity=5,
        window_seconds=60.0,
    )
    id_svc = IdentityService(container)
    id_svc._enforce_otp_ip_rate_limit(action="request", client_ip="203.0.113.99", capacity=5)
    for key in container.rate_limiter._buckets:
        assert "198.51.100." not in key
        assert "203.0.113." not in key

    # 4. extract_client_ip respects trust_proxy_headers & trusted_proxy_hops and blocks X-Real-IP spoof
    dev_req = _make_request(
        headers={"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "5.6.7.8"},
        client_host="10.0.0.99",
        settings=Settings(_env_file=None, environment="dev"),
    )
    assert extract_client_ip(dev_req) == "10.0.0.99"

    prod_settings = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        allow_local_blob_storage_in_prod=True,
        trusted_proxy_hops=2,
    )
    xff_req = _make_request(
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.12, 10.1.2.3"},
        client_host="10.0.0.99",
        settings=prod_settings,
    )
    assert extract_client_ip(xff_req) == "198.51.100.12"

    # Malformed X-Forwarded-For MUST NOT fall back to spoofable X-Real-IP!
    malformed_xff_req = _make_request(
        headers={"X-Forwarded-For": "not-an-ip", "X-Real-IP": "1.1.1.1"},
        client_host="10.0.0.99",
        settings=prod_settings,
    )
    assert extract_client_ip(malformed_xff_req) == "10.0.0.99"


# =============================================================================
# 7. Dispute Ledger P1-6 Regression (Recurring Distinct Charges vs Follow-Up Re-Mentions)
# =============================================================================


def _entry(happened_on: str, title: str, summary: str) -> DisputeLedgerEntry:
    amts = extract_cny_amounts(f"{title} {summary}")
    return DisputeLedgerEntry(
        id=new_id(),
        record_id=new_id(),
        kind="note",
        happened_on=happened_on,
        recorded_at=datetime(2026, 12, 31, 8, 0, tzinfo=UTC),
        title=title,
        summary=summary,
        amounts=amts,
        amount_total=round(sum(amts), 2),
        countermeasure=None,
        is_evidence=False,
        evidence_kind=None,
        evidence_sha256=None,
        evidence_ingested_at=None,
        media_url=None,
    )


def test_dispute_ledger_sums_recurring_distinct_charges_and_deduplicates_followups() -> None:
    now = datetime(2026, 12, 31, 8, 0, tzinfo=UTC)

    # 1. Distinct monthly recurring charges (1月/2月/3月房租1800元未转) -> 5400.0
    monthly = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友甲",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-01-05", "1月房租", "1月房租1800元未转"),
            _entry("2026-02-05", "2月房租", "2月房租1800元未转"),
            _entry("2026-03-05", "3月房租", "3月房租1800元未转"),
        ],
    )
    assert monthly.total_amount == 5400.0

    # 2. Even when logged on the same day, distinct billing periods (1月/2月/3月) sum to 5400.0
    same_day_periods = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友甲",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-03-10", "补录1月", "1月房租1800元未转"),
            _entry("2026-03-10", "补录2月", "2月房租1800元未转"),
            _entry("2026-03-10", "补录3月", "3月房租1800元未转"),
        ],
    )
    assert same_day_periods.total_amount == 5400.0

    # 3. Genuine follow-up / chase re-mention deduplicates cleanly -> 1800.0
    followup = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友乙",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-08-19", "借款留痕", "微信转账借出1800元"),
            _entry("2026-09-19", "催还记录", "之前借的1800元还是没还"),
        ],
    )
    assert followup.total_amount == 1800.0

    # 4. Mixed recurring + chase -> 3600.0 (1月 + 2月 counted; chase of 1月 deduplicated)
    mixed = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友丙",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-01-05", "1月房租", "1月房租1800元未转"),
            _entry("2026-01-15", "催问1月", "催问1月房租1800元什么时候转"),
            _entry("2026-02-05", "2月房租", "2月房租1800元未转"),
        ],
    )
    assert mixed.total_amount == 3600.0

    # 5. Same-day duplicate receipt deduplicates (1800.0), while explicit second loan sums (3600.0)
    same_day_dup = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友丁",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-08-19", "借款记录", "借出1800元"),
            _entry("2026-08-19", "转账凭证", "微信转账电子回单1800元"),
        ],
    )
    assert same_day_dup.total_amount == 1800.0

    same_day_second = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友丁",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry("2026-08-19", "第一笔", "借出1800元"),
            _entry("2026-08-19", "第二笔", "下午又借了1800元"),
        ],
    )
    assert same_day_second.total_amount == 3600.0

    # 6. Zhao Kai canonical 3-entry demo timeline remains exact ¥2,112.00
    zhaokai = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友赵凯",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[
            _entry(
                "2026-08-19",
                "借款留痕",
                "室友赵凯借钱留痕：2026-08-19 微信转账借出 ¥1,800，已存微信转账电子回单。",
            ),
            _entry(
                "2026-10-12",
                "二次催问",
                "室友赵凯 9 月、10 月各问过一次 ¥1,800 借款均回复「下周转」；水电公摊多次装傻拖延，8 到 10 月累计少转水电差额 ¥312。",
            ),
            _entry(
                "2026-11-16",
                "聊天记录",
                "我：8月19号借的1800什么时候转；我：加上水电差额312一共2112；室友赵凯：最近手头紧别催",
            ),
        ],
    )
    assert zhaokai.total_amount == 2112.0
    assert zhaokai.formatted_total_amount == "¥2,112.00"
