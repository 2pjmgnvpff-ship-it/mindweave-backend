"""Pure hermetic unit tests for Round 2 security, craft, storage, push, and ledger fixes (zero PG)."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from mindweave.core.config import Settings
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.dependencies import AppContainer
from mindweave.core.ids import new_id
from mindweave.core.storage import S3EncryptedBlobStore, _sigv4_sign_headers
from mindweave.main import create_app
from mindweave.modules.memory.infra.forget_provenance import _format_episode_summary
from mindweave.modules.people.domain.dispute_ledger import (
    DisputeLedgerEntry,
    build_dispute_ledger_export,
    compute_entry_amount_total,
    extract_cny_amounts,
)
from mindweave.modules.reminders.infra.push import (
    PushMessage,
    UnconfiguredPushAdapter,
    build_push_dispatcher,
)
from mindweave.shared.enums import PushPlatform, Tier

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_r2_prod_unconfigured_push_fails_honestly_instead_of_faking_delivered() -> None:
    prod_settings = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    dispatcher = build_push_dispatcher(prod_settings)
    now = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)

    apns_rcpt = await dispatcher.send(
        PushMessage(
            user_id=new_id(),
            reminder_id=new_id(),
            device_id=new_id(),
            platform=PushPlatform.IOS_APNS,
            push_token="deadbeef" * 8,
            title="心络",
            body="有 1 条近期日程提醒，点开查看",
            deeplink_path="/reminders",
            scheduled_for=now,
            lead_day=0,
        )
    )
    assert apns_rcpt.delivered is False
    assert apns_rcpt.failure_reason == "apns_not_configured"
    assert apns_rcpt.provider_message_id is None

    wp_rcpt = await dispatcher.send(
        PushMessage(
            user_id=new_id(),
            reminder_id=new_id(),
            device_id=new_id(),
            platform=PushPlatform.WEB_PUSH,
            push_token="https://push.example/sub/1",
            title="心络",
            body="有 1 条近期日程提醒，点开查看",
            deeplink_path="/reminders",
            scheduled_for=now,
            lead_day=0,
        )
    )
    assert wp_rcpt.delivered is False
    assert wp_rcpt.failure_reason == "web_push_not_configured"
    assert isinstance(dispatcher._apns, UnconfiguredPushAdapter)
    assert isinstance(dispatcher._web_push, UnconfiguredPushAdapter)


@pytest.mark.asyncio
async def test_r2_s3_sigv4_does_not_double_encode_spaces_or_non_ascii_keys() -> None:
    url = "https://oss-cn-shanghai.aliyuncs.com/mw-blobs/mindweave/u1/2026%20%E6%88%AA%E5%9B%BE.png"
    fixed_now = datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC)
    hdrs = _sigv4_sign_headers(
        method="PUT",
        url=url,
        query="",
        payload=b"hello",
        region="cn-shanghai",
        access_key="ak-demo",
        secret_key="sk-demo",
        now_utc=fixed_now,
    )
    # Manually compute expected SigV4 signature against single-encoded canonical URI (`%20`, NEVER `%2520`)
    import hmac

    expected_canonical_uri = quote("/mw-blobs/mindweave/u1/2026 截图.png", safe="/-_.~")
    assert "%2520" not in expected_canonical_uri
    assert expected_canonical_uri == urlsplit(url).path
    payload_hash = sha256(b"hello").hexdigest()
    canonical_headers = (
        f"host:oss-cn-shanghai.aliyuncs.com\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:20261229T080000Z\n"
    )
    canonical_request = "\n".join(
        [
            "PUT",
            expected_canonical_uri,
            "",
            canonical_headers,
            "host;x-amz-content-sha256;x-amz-date",
            payload_hash,
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            "20261229T080000Z",
            "20261229/cn-shanghai/s3/aws4_request",
            sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    k_date = hmac.new(b"AWS4sk-demo", b"20261229", sha256).digest()
    k_region = hmac.new(k_date, b"cn-shanghai", sha256).digest()
    k_service = hmac.new(k_region, b"s3", sha256).digest()
    k_signing = hmac.new(k_service, b"aws4_request", sha256).digest()
    expected_sig = hmac.new(k_signing, string_to_sign.encode(), sha256).hexdigest()
    assert f"Signature={expected_sig}" in hdrs["authorization"]

    # Roundtrip put/get with space + Chinese key through S3EncryptedBlobStore
    store_map: dict[str, bytes] = {}

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            store_map[req.url.path] = req.content
            return httpx.Response(200)
        if req.method == "GET":
            return httpx.Response(200, content=store_map[req.url.path])
        return httpx.Response(204)

    cipher = EnvelopeCipher(EnvKekProvider(kek_hex="11" * 32, kek_id="k1"))
    s3 = S3EncryptedBlobStore(
        bucket="mw-blobs",
        endpoint_url="https://oss-cn-shanghai.aliyuncs.com",
        region="cn-shanghai",
        access_key_id="ak-demo",
        secret_access_key="sk-demo",
        cipher=cipher,
        transport=httpx.MockTransport(_handler),
    )
    uid = new_id()
    dek = b"\x55" * 32
    key = f"{uid}/2026 截图 测试.png"
    await s3.put_encrypted(
        user_id=uid, dek=dek, object_key=key, plaintext=b"img-bytes", content_type="image/png"
    )
    dec, _ = await s3.get_decrypted(user_id=uid, dek=dek, object_key=key)
    assert dec == b"img-bytes"


def test_r2_prod_settings_and_deploy_script_fail_fast_on_ephemeral_local_storage() -> None:
    with pytest.raises(ValidationError, match="ephemeral local blob_storage_backend"):
        Settings(
            _env_file=None,
            environment="prod",
            ai_primary_provider="dashscope",
            kek_hex="aa" * 32,
            jwt_secret="s" * 40,
            blob_storage_backend="local",
        )

    # S3 configured passes cleanly
    s3_ok = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        blob_storage_backend="s3",
        s3_bucket="mw-prod-blobs",
        s3_endpoint_url="https://oss-cn-shanghai.aliyuncs.com",
        s3_access_key_id="ak",
        s3_secret_access_key="sk",
    )
    assert s3_ok.blob_storage_backend == "s3"

    # deploy_cloudrun.sh in prod fails closed when S3 is not configured and ALLOW_SINGLE_NODE_LOCAL_BLOBS is unset
    res = subprocess.run(
        ["/usr/bin/bash", str(REPO_ROOT / "scripts" / "deploy_cloudrun.sh")],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "MINDWEAVE_ENVIRONMENT": "prod_cn",
            "MINDWEAVE_APP_DATABASE_URL_SECRET": "app-db:latest",
            "MINDWEAVE_SYSTEM_DATABASE_URL_SECRET": "sys-db:latest",
            "MINDWEAVE_KEK_HEX_SECRET": "kek:latest",
            "MINDWEAVE_JWT_SECRET_SECRET": "jwt:latest",
            "CORS_ORIGINS": '["https://app.mindweave.cn"]',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "ephemeral local blob storage" in res.stderr

    # Dockerfile provides slim PG-free runtime-prod stage
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "AS runtime-prod" in dockerfile_text
    prod_stage = dockerfile_text.split("AS runtime-prod", 1)[1].split("FROM runtime-prod", 1)[0]
    assert "postgresql-15" not in prod_stage


def test_r2_dispute_ledger_per_entry_subtotal_not_double_counted() -> None:
    text = "截至11月18日赵凯仍未归还1800元借款及312元水电，合计2112元，已保留截图。"
    amts = extract_cny_amounts(text)
    assert compute_entry_amount_total(text, amts) == 2112.0

    now = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)
    entry = DisputeLedgerEntry(
        id=new_id(),
        record_id=new_id(),
        kind="note",
        happened_on="2026-12-18",
        recorded_at=now,
        title="第二次留证汇总",
        summary=text,
        amounts=amts,
        amount_total=round(
            sum(amts), 2
        ),  # Even if caller passes naive sum (4224.0), builder fixes it!
        countermeasure="已保留截图",
        is_evidence=False,
        evidence_kind=None,
        evidence_sha256=None,
        evidence_ingested_at=None,
        media_url=None,
    )
    ledger = build_dispute_ledger_export(
        person_id=new_id(),
        person_name="室友赵凯",
        role_tag="合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[entry],
    )
    assert ledger.entries[0].amount_total == 2112.0
    assert ledger.total_amount == 2112.0
    assert "¥4,224.00" not in ledger.markdown
    assert "¥4,224.00" not in ledger.plain_text
    assert "¥2,112.00" in ledger.markdown
    assert "¥2,112.00" in ledger.plain_text


def test_r2_episode_summary_deduplicates_truncated_title_prefix() -> None:
    title = "今晚和满子去吃了铜锅涮肉，她提醒我…"
    body = "今晚和满子去吃了铜锅涮肉，她提醒我下次别点麻酱多放醋。"
    res = _format_episode_summary(title, body)
    assert res == body
    assert res.count("今晚和满子去吃了铜锅涮肉") == 1


@pytest.mark.asyncio
async def test_r2_favicon_200_and_auth_capabilities_dev_otp_flag() -> None:
    dev_settings = Settings(
        _env_file=None,
        environment="dev",
        expose_dev_otp_in_response=True,
        allow_dev_mock_apple_auth=False,
    )
    app_dev = create_app(container=AppContainer.build(dev_settings))
    async with AsyncClient(transport=ASGITransport(app=app_dev), base_url="http://test") as client:
        fav = await client.get("/favicon.ico?v=25")
        assert fav.status_code == 200
        assert "icon" in (fav.headers.get("content-type") or "")
        assert len(fav.content) > 100

        cap = await client.get("/v1/auth/capabilities")
        assert cap.status_code == 200
        assert cap.json()["devQuickLoginEnabled"] is True
        assert cap.json()["emailOtpEnabled"] is True

    prod_settings = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="dashscope",
        kek_hex="aa" * 32,
        jwt_secret="s" * 40,
        allow_local_blob_storage_in_prod=True,
        smtp_host="smtp.example.cn",
        expose_dev_otp_in_response=False,
        allow_dev_mock_apple_auth=False,
    )
    app_prod = create_app(container=AppContainer.build(prod_settings))
    async with AsyncClient(transport=ASGITransport(app=app_prod), base_url="http://test") as client:
        cap_prod = await client.get("/v1/auth/capabilities")
        assert cap_prod.status_code == 200
        assert cap_prod.json()["devQuickLoginEnabled"] is False
