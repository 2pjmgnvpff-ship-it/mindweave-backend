"""Unit & contract tests for Task 12: GB 45438-2025 Appendix E AIGC Provenance, Colloquial CNY Dispute Ledger, and AI Governance APIs."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from mindweave.core.dependencies import AppContainer
from mindweave.core.ids import new_id
from mindweave.core.orm import AuditLogRow
from mindweave.main import create_app
from mindweave.modules.companion.application.dto import ChatMessageDto, ChatTurnResponse
from mindweave.modules.data_rights.domain.models import ExportMediaItem, package_export_zip
from mindweave.modules.people.domain.dispute_ledger import (
    DisputeLedgerEntry,
    build_dispute_ledger_export,
    extract_cny_amounts,
    parse_colloquial_cny_amount,
)
from mindweave.shared.aigc_provenance import (
    GB45438_REQUIRED_KEYS,
    build_aigc_http_headers,
    build_gb45438_aigc_envelope,
    sign_c2pa_manifest_if_available,
    validate_gb45438_aigc_label,
)
from mindweave.shared.enums import ChatRole, SafetyCategory, Tier

# ============================================================================
# 1. `bde-labs/aigc-label-check` (`MIT`) GB 45438-2025 Appendix E Builder & Linter
# ============================================================================


def test_gb45438_aigc_envelope_has_exact_7_printable_ascii_fields() -> None:
    env = build_gb45438_aigc_envelope(
        content_id="msg-2026-12-24_001",
        label="1",
        provider_code="MindWeave-CN",
    )
    assert tuple(env.keys()) == GB45438_REQUIRED_KEYS
    assert set(env.keys()) == {
        "Label",
        "ContentProducer",
        "ProduceID",
        "ReservedCode1",
        "ContentPropagator",
        "PropagateID",
        "ReservedCode2",
    }
    for key, val in env.items():
        assert isinstance(val, str) and len(val) >= 1, f"Empty/non-str field {key}"
        assert all(0x21 <= ord(ch) <= 0x7E for ch in val), f"Non-0x21..0x7E char in {key}={val!r}"

    assert validate_gb45438_aigc_label(env) == []
    assert validate_gb45438_aigc_label({"AIGC": env}) == []


def test_validate_gb45438_aigc_label_rejects_chinese_spaces_missing_keys_and_bad_label() -> None:
    valid = build_gb45438_aigc_envelope(content_id="exp-001")

    with_chinese = {**valid, "ContentProducer": "心络MindWeave"}
    errs_cn = validate_gb45438_aigc_label(with_chinese)
    assert any("ContentProducer" in e for e in errs_cn)

    with_space = {**valid, "ContentPropagator": "Mind Weave CN"}
    errs_sp = validate_gb45438_aigc_label(with_space)
    assert any("ContentPropagator" in e for e in errs_sp)

    bad_label = {**valid, "Label": "4"}
    assert any("Label" in e for e in validate_gb45438_aigc_label(bad_label))

    non_str = {**valid, "ProduceID": 12345}
    assert any("ProduceID" in e for e in validate_gb45438_aigc_label(non_str))

    missing_key = {k: v for k, v in valid.items() if k != "ReservedCode2"}
    assert any("ReservedCode2" in e for e in validate_gb45438_aigc_label(missing_key))


def test_aigc_http_headers_and_optional_c2pa_hook() -> None:
    headers = build_aigc_http_headers(content_id="turn-123", model_id="gemini-helium")
    assert headers["Content-Usage"] == "train-ai=n, ai-use=n"
    assert "machine-generated" in headers["AI-Disclosure"]
    assert "GB45438-2025" in headers["X-MindWeave-AIGC-Label"]

    raw_png = b"\x89PNG\r\n\x1a\nraw-synthetic-card"
    out_bytes, meta = sign_c2pa_manifest_if_available(
        raw_png,
        mime_type="image/png",
        content_id="card-001",
    )
    assert isinstance(out_bytes, bytes)
    assert validate_gb45438_aigc_label(meta["AIGC"]) == []
    assert isinstance(meta["c2paAvailable"], bool)


# ============================================================================
# 2. `dispute_ledger.py`: `cn2an` Colloquial CNY + GB 45438 Envelope + Raw Hash Integrity
# ============================================================================


@pytest.mark.parametrize(
    ("text", "expected_decimal", "expected_floats"),
    [
        ("欠了一千八百五", Decimal("1850.00"), [1850.0]),
        ("转了三千二", Decimal("3200.00"), [3200.0]),
        ("借了两千五百块", Decimal("2500.00"), [2500.0]),
        ("少转水电差额三百一十二块五", Decimal("312.50"), [312.5]),
        ("一千八百五", Decimal("1850.00"), [1850.0]),
    ],
)
def test_dispute_ledger_parses_colloquial_chinese_cny_amounts(
    text: str,
    expected_decimal: Decimal,
    expected_floats: list[float],
) -> None:
    assert parse_colloquial_cny_amount(text) == expected_decimal
    assert extract_cny_amounts(text) == expected_floats


def test_dispute_ledger_export_attaches_gb45438_aigc_and_preserves_evidence_sha256() -> None:
    raw_receipt_bytes = b"\xff\xd8\xff\xe0RAW-BANK-RECEIPT-JPEG-EVIDENCE-BYTES"
    original_sha256 = hashlib.sha256(raw_receipt_bytes).hexdigest()

    person_id = new_id()
    rec_id = new_id()
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    amounts = extract_cny_amounts("2026年八月十九日 欠了一千八百五，已留痕电子回单")
    assert amounts == [1850.0]

    entry = DisputeLedgerEntry(
        id=new_id(),
        record_id=rec_id,
        kind="photo",
        happened_on="2026-08-19",
        recorded_at=now,
        title="合租押金欠条",
        summary="欠了一千八百五，已留痕电子回单",
        amounts=amounts,
        amount_total=sum(amounts),
        countermeasure="已留痕电子回单",
        is_evidence=True,
        evidence_kind="transfer_receipt",
        evidence_sha256=original_sha256,
        evidence_ingested_at="2026-08-19T12:00:00Z",
        media_url=None,
    )
    ledger = build_dispute_ledger_export(
        person_id=person_id,
        person_name="张室友",
        role_tag="前合租室友",
        tier=Tier.SILVER,
        generated_at=now,
        entries=[entry],
    )
    assert ledger.total_amount == 1850.0
    assert validate_gb45438_aigc_label(ledger.aigc) == []
    assert ledger.evidence_manifest[0].evidence_sha256 == original_sha256


# ============================================================================
# 3. Companion DTOs & Data Rights Export Archive GB 45438 + Raw Evidence Integrity
# ============================================================================


def test_companion_dtos_and_data_rights_export_preserve_raw_evidence_bytes() -> None:
    now = datetime(2026, 12, 24, 11, 0, tzinfo=UTC)
    pid = new_id()
    tid = new_id()
    user_msg = ChatMessageDto(
        id=new_id(),
        person_id=pid,
        thread_id=tid,
        role=ChatRole.USER,
        content="帮我理一下证据时间线",
        tier_snapshot=Tier.SILVER,
        safety_category=SafetyCategory.NORMAL,
        created_at=now,
    )
    asst_msg = ChatMessageDto(
        id=new_id(),
        person_id=pid,
        thread_id=tid,
        role=ChatRole.ASSISTANT,
        content="按时间线看，8月19日他欠了1850元。",
        tier_snapshot=Tier.SILVER,
        safety_category=SafetyCategory.NORMAL,
        created_at=now,
    )
    assert user_msg.aigc is None
    assert asst_msg.aigc is not None
    assert validate_gb45438_aigc_label(asst_msg.aigc) == []

    turn = ChatTurnResponse(
        message_id=asst_msg.id,
        user_message=user_msg,
        assistant_message=asst_msg,
        tier_snapshot=Tier.SILVER,
    )
    wire = turn.to_wire_payload()
    assert "AIGC" in wire
    assert validate_gb45438_aigc_label(wire["AIGC"]) == []

    # Verify data_rights ZIP export attaches BOTH strict `"AIGC"` AND legacy `"_aigcMetadata"`
    # while leaving user-uploaded photo/audio evidence bytes 100% untouched!
    raw_photo = b"\x89PNG\r\n\x1a\nUSER_RAW_SCREENSHOT_EVIDENCE_DO_NOT_MUTATE"
    raw_voice = b"OggS\x00\x02USER_RAW_VOICE_EVIDENCE_DO_NOT_MUTATE"
    photo_sha = hashlib.sha256(raw_photo).hexdigest()
    voice_sha = hashlib.sha256(raw_voice).hexdigest()

    bundle = package_export_zip(
        export_id="exp-20261224-01",
        user_id="user-001",
        exported_at_iso="2026-12-24T11:00:00+00:00",
        sections={"persons": [], "materials": [], "facts": [], "reminders": [], "chatMessages": []},
        media_items=[
            ExportMediaItem(
                object_key="u1/photos/receipt.png",
                archive_path="media/receipt.png",
                content_type="image/png",
                data=raw_photo,
            ),
            ExportMediaItem(
                object_key="u1/audio/record.ogg",
                archive_path="media/record.ogg",
                content_type="audio/ogg",
                data=raw_voice,
            ),
        ],
        include_manifest=True,
    )

    with zipfile.ZipFile(io.BytesIO(bundle.zip_bytes), "r") as zf:
        data_doc = json.loads(zf.read("data.json").decode("utf-8"))
        manifest_doc = json.loads(zf.read("manifest.json").decode("utf-8"))
        comment_doc = json.loads(zf.comment.decode("utf-8"))

        assert validate_gb45438_aigc_label(data_doc["AIGC"]) == []
        assert validate_gb45438_aigc_label(manifest_doc["AIGC"]) == []
        assert validate_gb45438_aigc_label(comment_doc["AIGC"]) == []
        # Legacy `_aigcMetadata` kept for 100% backward compatibility
        assert data_doc["_aigcMetadata"]["standard"] == "GB 45438-2025"

        # Raw user evidence bytes & SHA-256 hashes MUST remain 100% bit-identical!
        assert zf.read("media/receipt.png") == raw_photo
        assert zf.read("media/record.ogg") == raw_voice
        assert hashlib.sha256(zf.read("media/receipt.png")).hexdigest() == photo_sha
        assert hashlib.sha256(zf.read("media/record.ogg")).hexdigest() == voice_sha


# ============================================================================
# 4. Compliance Endpoints (`/v1/me/ai-consent`, `/v1/ai/feedback`) & AIGC Headers
# ============================================================================


@pytest.mark.asyncio
async def test_ai_consent_and_feedback_endpoints_and_disclosure_headers(
    db_container: AppContainer,
) -> None:
    app = create_app(container=db_container)
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated calls must return 401
        unauth = await client.get("/v1/me/ai-consent")
        assert unauth.status_code == 401

        # Authenticate new user via Email OTP
        otp_req = await client.post(
            "/v1/auth/email/otp:request",
            json={"email": "compliance.user@example.com", "purpose": "login"},
        )
        assert otp_req.status_code == 200
        otp_body = otp_req.json()
        ver_resp = await client.post(
            "/v1/auth/email/otp:verify",
            json={
                "email": "compliance.user@example.com",
                "challengeId": otp_body["challengeId"],
                "code": otp_body["devOtpCode"],
            },
        )
        assert ver_resp.status_code == 200
        auth_headers = {"Authorization": f"Bearer {ver_resp.json()['accessToken']}"}

        # 1. Initial GET /v1/me/ai-consent -> granted=False
        get_init = await client.get("/v1/me/ai-consent", headers=auth_headers)
        assert get_init.status_code == 200
        assert get_init.json()["granted"] is False
        assert get_init.json()["trainAiOptOut"] is True

        # 2. PUT /v1/me/ai-consent -> grant, then revoke
        put_grant = await client.put(
            "/v1/me/ai-consent",
            headers=auth_headers,
            json={"granted": True, "policyVersion": "2026.12"},
        )
        assert put_grant.status_code == 200
        assert put_grant.json()["granted"] is True
        assert put_grant.json()["policyVersion"] == "2026.12"

        get_after = await client.get("/v1/me/ai-consent", headers=auth_headers)
        assert get_after.status_code == 200
        assert get_after.json()["granted"] is True

        put_revoke = await client.put(
            "/v1/me/ai-consent",
            headers=auth_headers,
            json={"granted": False, "policyVersion": "2026.12"},
        )
        assert put_revoke.status_code == 200
        assert put_revoke.json()["granted"] is False
        assert put_revoke.json()["revokedAt"] is not None

        # 3. POST /v1/ai/feedback -> returns receiptId, writes zero-PII audit log, attaches Content-Usage header
        fb_resp = await client.post(
            "/v1/ai/feedback",
            headers=auth_headers,
            json={
                "category": "hallucination",
                "targetId": f"msg-{uuid4()}",
                "reason": "AI记错了日期，顺便测试手机号脱敏 13812345678 不落审计库",
            },
        )
        assert fb_resp.status_code in (200, 201)
        assert fb_resp.headers.get("Content-Usage") == "train-ai=n, ai-use=n"
        assert "X-MindWeave-AIGC-Label" in fb_resp.headers
        assert "AI-Disclosure" in fb_resp.headers

        fb_body = fb_resp.json()
        receipt_id = fb_body["receiptId"]
        assert receipt_id
        assert fb_body["status"] == "recorded"

        # Verify zero-PII AuditLogRow exists in DB
        async with db_container.db.system_session() as sys_sess:
            audit_rows = list(
                (
                    await sys_sess.scalars(
                        select(AuditLogRow).where(AuditLogRow.action == "ai.feedback_submitted")
                    )
                ).all()
            )
            matching_rows = [r for r in audit_rows if str(r.id) == receipt_id]
            assert len(matching_rows) == 1
            assert matching_rows[0].metadata_json["hasReason"] is True
            assert len(matching_rows[0].metadata_json["reasonSha256"]) == 32
            assert "sanitizedExcerpt" not in matching_rows[0].metadata_json
            serialized_meta = json.dumps([r.metadata_json for r in audit_rows], ensure_ascii=False)
            assert "13812345678" not in serialized_meta
            assert "AI记错了日期" not in serialized_meta

        # 4. Verify AI companion generation endpoint also carries `Content-Usage: train-ai=n, ai-use=n`
        person_resp = await client.post(
            "/v1/persons",
            headers={**auth_headers, "Idempotency-Key": f"idem-{uuid4()}"},
            json={"nameCn": "阿泽", "tier": "gold"},
        )
        assert person_resp.status_code == 201
        pid = person_resp.json()["id"]

        chat_resp = await client.post(
            f"/v1/persons/{pid}/chat/messages?stream=false",
            headers={**auth_headers, "Idempotency-Key": f"idem-{uuid4()}"},
            json={"message": "阿泽最近怎么样？"},
        )
        assert chat_resp.status_code == 200
        assert chat_resp.headers.get("Content-Usage") == "train-ai=n, ai-use=n"
        assert "AI-Disclosure" in chat_resp.headers
        assert "X-MindWeave-AIGC-Label" in chat_resp.headers
        assert validate_gb45438_aigc_label(chat_resp.json()["AIGC"]) == []
