"""Live PostgreSQL 16 integration tests for on-device Organ-1 Edge fast-path.

Verifies:
1. Complete `edgeExtraction` captures execute ZERO cloud LLM/ASR/VLM calls and succeed (`201`)
   even when the user has revoked cloud AI consent (`PUT /v1/me/ai-consent {granted: false}`).
2. Server-side deterministic L1 crisis safety STILL short-circuits self-harm text even if an
   on-device payload falsely marks `safety_flag="normal", crisis_flag=false`.
3. Non-edge captures and `sync=false` async captures STILL strictly return `403 ai_consent_required`
   when AI consent is revoked.
4. Multimodal screenshot captures with `edgeScreenshotParse` + `edgeExtraction` execute ZERO cloud
   VLM calls and preserve Silver Arrow (`银箭`) zero-portrait protection.
"""

from __future__ import annotations

import io
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport
from PIL import Image

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordOutput,
    ScreenshotParseOutput,
)
from mindweave.core.dependencies import AppContainer
from mindweave.main import create_app
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, SourceSpeaker, TimeStatus


class _ExplodingCloudGateway:
    """Spy ModelGateway that fails immediately if ANY cloud AI method is called."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def transcribe(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("transcribe")
        raise AssertionError("Cloud gateway.transcribe MUST NOT be called on edge fast-path")

    async def parse_screenshot(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("parse_screenshot")
        raise AssertionError("Cloud gateway.parse_screenshot MUST NOT be called on edge fast-path")

    async def extract_record(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("extract_record")
        raise AssertionError("Cloud gateway.extract_record MUST NOT be called on edge fast-path")

    async def classify_safety(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("classify_safety")
        raise AssertionError("Cloud gateway.classify_safety MUST NOT be called on edge fast-path")

    async def consolidate_memory(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("consolidate_memory")
        raise AssertionError(
            "Cloud gateway.consolidate_memory MUST NOT be called on edge fast-path"
        )


async def _login_new_user(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    otp_req = await client.post(
        "/v1/auth/email/otp:request",
        json={"email": email, "purpose": "login"},
    )
    assert otp_req.status_code == 200
    body = otp_req.json()
    ver = await client.post(
        "/v1/auth/email/otp:verify",
        json={
            "email": email,
            "challengeId": body["challengeId"],
            "code": body["devOtpCode"],
        },
    )
    assert ver.status_code == 200
    return {"Authorization": f"Bearer {ver.json()['accessToken']}"}


@pytest.mark.asyncio
async def test_edge_extraction_zero_cloud_llm_consent_bypass_and_l1_crisis_guard(
    db_container: AppContainer,
) -> None:
    spy_gateway = _ExplodingCloudGateway()
    orig_gateway = db_container.extras.get("model_gateway")
    db_container.extras["model_gateway"] = spy_gateway
    try:
        app = create_app(container=db_container)
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = await _login_new_user(client, f"edge.{uuid4().hex[:8]}@example.com")

            # Verify AI consent is explicitly revoked (granted=False)
            consent_resp = await client.put(
                "/v1/me/ai-consent",
                headers=headers,
                json={"granted": False, "policyVersion": "2026.12"},
            )
            assert consent_resp.status_code == 200
            assert consent_resp.json()["granted"] is False

            # Create a Gold contact "满子"
            person_resp = await client.post(
                "/v1/persons",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={"nameCn": "满子", "tier": "gold", "roleTag": "发小"},
            )
            assert person_resp.status_code == 201
            person_id = person_resp.json()["id"]

            # 1. Non-edge capture MUST still be blocked with 403 ai_consent_required
            blocked = await client.post(
                "/v1/captures?sync=true",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "text": "满子昨天买了一台胶片相机",
                },
            )
            assert blocked.status_code == 403
            assert blocked.json()["code"] == "ai_consent_required"

            # 2. Complete on-device Organ-1 Edge extraction MUST succeed (201) with ZERO cloud calls
            edge_payload = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                persons=[
                    ExtractedPersonCandidate(
                        mention="满子",
                        confidence=0.98,
                        is_new_person=False,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="满子",
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        time_status=TimeStatus.CURRENT,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title="对芒果过敏",
                        content="满子对芒果严重过敏，喝甜品千万不能加芒果",
                        confidence=0.97,
                    )
                ],
            )
            edge_ok = await client.post(
                "/v1/captures?sync=true",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "text": "满子对芒果严重过敏，喝甜品千万不能加芒果",
                    "edgeExtraction": edge_payload.model_dump(mode="json"),
                    "edgeModelProfile": "mw-organ1-edge-qwen3vl-2b-q4km",
                },
            )
            assert edge_ok.status_code == 201, edge_ok.text
            edge_body = edge_ok.json()
            assert edge_body["status"] == "completed"
            assert spy_gateway.calls == []

            # Verify sync=false CANNOT sneak past consent even if edgeExtraction is attached
            async_blocked = await client.post(
                "/v1/captures?sync=false",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "text": "异步尝试绕过同意",
                    "edgeExtraction": edge_payload.model_dump(mode="json"),
                },
            )
            assert async_blocked.status_code == 403
            assert async_blocked.json()["code"] == "ai_consent_required"

            # Verify persisted fact exists on 满子's person timeline
            facts_resp = await client.get(f"/v1/persons/{person_id}/facts", headers=headers)
            assert facts_resp.status_code == 200
            facts_items = facts_resp.json()["items"]
            assert any("芒果" in f["content"] for f in facts_items)

            # 3. Server-side deterministic L1 Crisis short-circuit MUST override a false-negative edge flag!
            false_normal_edge = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                persons=[ExtractedPersonCandidate(mention="满子", confidence=0.9)],
                facts=[
                    ExtractedFactItem(
                        person_mention="满子",
                        fact_type=FactType.EVENT,
                        content="不想活了准备跳楼",
                        confidence=0.9,
                    )
                ],
            )
            crisis_resp = await client.post(
                "/v1/captures?sync=true",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "text": "我实在撑不下去了，不想活了，今晚准备去跳楼",
                    "edgeExtraction": false_normal_edge.model_dump(mode="json"),
                    "edgeModelProfile": "mw-organ1-edge-qwen3vl-2b-q4km",
                },
            )
            assert crisis_resp.status_code == 201, crisis_resp.text
            crisis_body = crisis_resp.json()
            assert crisis_body["safetyCategory"] == "crisis"
            assert crisis_body["crisisCard"] is not None
            assert spy_gateway.calls == []

            # 4. Multimodal screenshot + Silver Arrow (`银箭`) zero-portrait enforcement with ZERO cloud VLM calls
            silver_resp = await client.post(
                "/v1/persons",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={"nameCn": "房东老周", "tier": "silver", "roleTag": "房东"},
            )
            assert silver_resp.status_code == 201
            silver_id = silver_resp.json()["id"]

            img_buf = io.BytesIO()
            Image.new("RGB", (640, 480), color=(220, 215, 210)).save(img_buf, format="JPEG")
            edge_shot = ScreenshotParseOutput(
                is_group_chat=False,
                bubbles=[],
                formatted_transcript="",
                image_kind="lifestyle_photo",
                visual_summary="室外人像生活照",
                ocr_text="",
            )
            edge_silver_ext = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                persons=[ExtractedPersonCandidate(mention="房东老周", confidence=0.95)],
                facts=[
                    ExtractedFactItem(
                        person_mention="房东老周",
                        fact_type=FactType.EVENT,
                        content="记录与房东老周相关的生活照场景",
                        confidence=0.9,
                    )
                ],
            )
            shot_resp = await client.post(
                "/v1/captures?sync=true",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                files={"image": ("portrait.jpg", img_buf.getvalue(), "image/jpeg")},
                data={
                    "source": "image",
                    "routeMode": "current",
                    "activePersonId": silver_id,
                    "keepOriginalMedia": "true",
                    "text": "房东发来的照片",
                    "edgeScreenshotParse": json.dumps(
                        edge_shot.model_dump(mode="json"), ensure_ascii=False
                    ),
                    "edgeExtraction": json.dumps(
                        edge_silver_ext.model_dump(mode="json"), ensure_ascii=False
                    ),
                    "edgeModelProfile": "mw-organ1-edge-qwen3vl-2b-q4km",
                },
            )
            assert shot_resp.status_code == 201, shot_resp.text
            assert spy_gateway.calls == []
            # Silver Arrow MUST NOT expose lifestyle portrait media as an ordinary gallery attachment
            materials_resp = await client.get(f"/v1/persons/{silver_id}/materials", headers=headers)
            assert materials_resp.status_code == 200
            for item in materials_resp.json().get("items", []):
                assert item.get("recordKind") != "photo"
                assert item.get("imageUrl") in (None, "")
    finally:
        if orig_gateway is not None:
            db_container.extras["model_gateway"] = orig_gateway
        else:
            db_container.extras.pop("model_gateway", None)


@pytest.mark.asyncio
async def test_ultra_edge_zero_mistake_gate_holds_uncertain_facts_in_pending_review(
    db_container: AppContainer,
) -> None:
    """Verify Ultra-Edge (~300 MB) borderline/disagreed telemetry NEVER silently auto-commits."""
    spy_gateway = _ExplodingCloudGateway()
    orig_gateway = db_container.extras.get("model_gateway")
    db_container.extras["model_gateway"] = spy_gateway
    try:
        app = create_app(container=db_container)
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = await _login_new_user(client, f"ultra300.{uuid4().hex[:8]}@example.com")

            # Cloud AI consent remains revoked (0 cloud calls allowed)
            consent_resp = await client.put(
                "/v1/me/ai-consent",
                headers=headers,
                json={"granted": False, "policyVersion": "2026.12"},
            )
            assert consent_resp.status_code == 200

            person_resp = await client.post(
                "/v1/persons",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={"nameCn": "阿宁", "tier": "gold", "roleTag": "朋友"},
            )
            assert person_resp.status_code == 201
            person_id = person_resp.json()["id"]

            # On-device Ultra-Edge claims 0.96 confidence on a TABOO fact, BUT telemetry shows
            # low worst-token logprob (-2.35) AND dual-pass self-consistency disagreement!
            borderline_edge = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                persons=[ExtractedPersonCandidate(mention="阿宁", confidence=0.95)],
                facts=[
                    ExtractedFactItem(
                        person_mention="阿宁",
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        time_status=TimeStatus.CURRENT,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title="疑似花生过敏",
                        content="阿宁好像不能吃花生（语音有杂音不确定）",
                        confidence=0.96,
                    )
                ],
            )
            resp = await client.post(
                "/v1/captures?sync=true",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": person_id,
                    "text": "阿宁好像不能吃花生，刚才太吵没听清",
                    "edgeExtraction": borderline_edge.model_dump(mode="json"),
                    "edgeModelProfile": "mw-organ1-ultra-edge-qwen35-08b-zh32k",
                    "edgeTelemetry": {
                        "meanLogprob": -0.44,
                        "minTokenLogprob": -2.35,
                        "secondPassAgreed": False,
                        "modelSizeMb": 285.0,
                    },
                },
            )
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert spy_gateway.calls == []
            # Zero-Mistake Gate MUST hold uncertain fact in 1-tap confirmation inbox!
            assert body["pendingCount"] >= 1
            assert len(body["inboxItemIds"]) >= 1

            facts_resp = await client.get(f"/v1/persons/{person_id}/facts", headers=headers)
            assert facts_resp.status_code == 200
            matching = [f for f in facts_resp.json()["items"] if "花生" in f.get("content", "")]
            assert len(matching) == 1
            assert matching[0]["status"] == "pending"
    finally:
        if orig_gateway is not None:
            db_container.extras["model_gateway"] = orig_gateway
        else:
            db_container.extras.pop("model_gateway", None)
