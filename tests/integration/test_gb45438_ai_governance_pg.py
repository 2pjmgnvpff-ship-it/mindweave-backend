"""Live PostgreSQL integration tests for AI consent enforcement, /v1/ai/feedback, and GB 45438 headers."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select

from mindweave.core.dependencies import AppContainer
from mindweave.core.orm import AuditLogRow
from mindweave.main import create_app
from mindweave.shared.aigc_provenance import (
    validate_gb45438_aigc_label,
)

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

        # 4. Revoked AI consent MUST block ALL AI routes with 403 `ai_consent_required`,
        #    while non-AI person CRUD & `/companion/forget` remain accessible!
        person_resp = await client.post(
            "/v1/persons",
            headers={**auth_headers, "Idempotency-Key": f"idem-{uuid4()}"},
            json={"nameCn": "阿泽", "tier": "gold"},
        )
        assert person_resp.status_code == 201
        pid = person_resp.json()["id"]

        for method, path, payload in (
            (
                "POST",
                f"/v1/persons/{pid}/chat/messages?stream=false",
                {"message": "阿泽最近怎么样？"},
            ),
            ("POST", f"/v1/persons/{pid}/chat/stream", {"message": "阿泽最近怎么样？"}),
            ("POST", "/v1/companion/global/chat", {"message": "大家最近怎么样？"}),
            ("POST", "/v1/companion/global/chat/stream", {"message": "大家最近怎么样？"}),
            ("POST", "/v1/captures", {"source": "text", "text": "阿泽爱喝乌龙茶"}),
            ("POST", "/v1/voice/ingest", {"source": "text", "text": "阿泽爱喝乌龙茶"}),
            ("GET", "/v1/companion/sparks", None),
        ):
            blocked = await client.request(
                method,
                path,
                headers={**auth_headers, "Idempotency-Key": f"idem-{uuid4()}"},
                json=payload,
            )
            assert blocked.status_code == 403, (
                f"Expected 403 on {method} {path}, got {blocked.status_code}: {blocked.text}"
            )
            assert blocked.json()["code"] == "ai_consent_required"

        # Non-AI `/companion/forget` MUST still succeed even while AI consent is revoked
        forget_ok = await client.post(
            "/v1/companion/forget",
            headers={**auth_headers, "Idempotency-Key": f"idem-{uuid4()}"},
            json={"topicQuery": "不存在的话题", "dryRun": True},
        )
        assert forget_ok.status_code == 200

        # 5. Re-enabling AI consent (`granted=True`) restores 200 + GB 45438 & Content-Usage headers
        re_grant = await client.put(
            "/v1/me/ai-consent",
            headers=auth_headers,
            json={"granted": True, "policyVersion": "2026.12"},
        )
        assert re_grant.status_code == 200
        assert re_grant.json()["granted"] is True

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
