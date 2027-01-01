"""TDD unit tests for Task 1: Multimodal Pre-Archive Contracts, Prompts & Dual-Port `ModelGateway` Routing."""

from __future__ import annotations

import base64
import json
from typing import Any, get_args

import httpx
import pytest
from pydantic import ValidationError

from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.gateway import ModelGateway, load_routing_config
from mindweave.ai.ports import ModelGatewayPort
from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ConsolidateMemoryInput,
    ContextFactItem,
    ExtractRecordInput,
    ImageKindLiteral,
    KnownPersonRef,
    ScreenshotParseOutput,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.scopes import UserScope


def test_screenshot_parse_output_backward_compat_and_multimodal_kinds() -> None:
    photo = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="双人鸳鸯火锅餐桌，清汤侧放着抽纸",
        detected_date="2026-08-22",
        detected_location="成都鸳鸯锅",
    )
    assert photo.bubbles == []
    assert photo.formatted_transcript == ""
    assert photo.detected_date == "2026-08-22"
    assert photo.detected_location == "成都鸳鸯锅"

    legacy = ScreenshotParseOutput()
    assert legacy.image_kind == "chat_screenshot"
    assert legacy.visual_summary == ""
    assert legacy.ocr_text == ""
    assert legacy.detected_date is None
    assert legacy.detected_location is None

    assert set(get_args(ImageKindLiteral)) == {
        "chat_screenshot",
        "lifestyle_photo",
        "documentary_receipt",
        "ticket_stub",
    }

    receipt = ScreenshotParseOutput(
        image_kind="documentary_receipt",
        visual_summary="微信转账电子回单",
        ocr_text="收款方：林溪 金额：¥1,850.00 备注：合租押金分摊",
        detected_date="2026-11-20",
    )
    assert receipt.image_kind == "documentary_receipt"
    assert "1,850.00" in receipt.ocr_text

    ticket = ScreenshotParseOutput(
        image_kind="ticket_stub",
        visual_summary="草莓音乐节双日票根",
        ocr_text="2026-10-03 成都国际非物质文化遗产博览园",
        detected_date="2026-10-03",
        detected_location="成都国际非物质文化遗产博览园",
    )
    assert ticket.image_kind == "ticket_stub"

    with pytest.raises(ValidationError):
        ScreenshotParseOutput.model_validate({"image_kind": "unknown_kind"})

    with pytest.raises(ValidationError):
        ScreenshotParseOutput.model_validate({"unexpected_field": "boom"})


def test_routing_yaml_and_settings_lora_extract_defaults() -> None:
    s = Settings(_env_file=None, environment="test")
    assert s.lora_extract_base_url == ""
    assert s.lora_extract_model == "mw-extract-safety-lora-v2"

    routing = load_routing_config()
    assert routing.tasks["parse_screenshot"].models["lora"] == "mw-extract-safety-lora-v2"

    gw = ModelGateway(s)
    assert gw._resolve_model("parse_screenshot", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("extract_record", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("consolidate_memory", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("safety_classify", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("summarize_thread", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("ask_relationship", "lora") == "mw-cupid-dpo-lora"


@pytest.mark.asyncio
async def test_gateway_routes_organ1_to_lora_extract_base_url_and_forwards_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_http: list[tuple[str, dict[str, Any]]] = []
    rec_id = new_id()
    person_id = new_id()

    async def _dual_vllm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_http.append((str(request.url), body))
        schema_info = body.get("response_format", {}).get("json_schema", {})
        schema_name = str(schema_info.get("name", ""))

        if "ScreenshotParseOutput" in schema_name:
            payload_json = json.dumps(
                {
                    "is_group_chat": False,
                    "bubbles": [],
                    "formatted_transcript": "",
                    "image_kind": "lifestyle_photo",
                    "visual_summary": "红油鸳鸯锅餐桌，老周座位面前全是清汤碗",
                    "ocr_text": "",
                    "detected_date": "2026-12-24",
                    "detected_location": "成都蜀九香火锅",
                },
                ensure_ascii=False,
            )
        elif "ExtractRecordOutput" in schema_name:
            payload_json = json.dumps(
                {
                    "safety_flag": "normal",
                    "crisis_flag": False,
                    "is_venting_or_irony": False,
                    "needs_disambiguation": False,
                    "scoped_person_locked": True,
                    "suggest_new_person": None,
                    "persons": [],
                    "facts": [
                        {
                            "person_mention": "老周",
                            "person_id": str(person_id),
                            "fact_type": "taboo",
                            "polarity": "negative",
                            "time_status": "current",
                            "source_speaker": "narrator",
                            "title": "不能吃辣",
                            "content": "吃鸳鸯火锅只捞清汤，吃不了辣",
                            "confidence": 0.95,
                        }
                    ],
                },
                ensure_ascii=False,
            )
        elif "ConsolidateMemoryOutput" in schema_name:
            payload_json = json.dumps(
                {
                    "action": "supersede",
                    "slot_key": "career::employer",
                    "superseded_indices": [0],
                    "dietary_conflict_indices": [],
                    "valid_at_iso": "2026-12-24",
                    "reason": "更新为新公司。",
                },
                ensure_ascii=False,
            )
        elif "SafetyClassifyOutput" in schema_name:
            payload_json = json.dumps(
                {
                    "category": "normal",
                    "is_hyperbole_or_joke": False,
                    "rationale_code": "normal",
                },
                ensure_ascii=False,
            )
        elif "CompanionChatOutput" in schema_name:
            payload_json = json.dumps(
                {
                    "safety_flag": "normal",
                    "reply_text": f"老周其实吃不了辣 [rec_{rec_id}]，下次约清汤锅最稳。",
                    "whisper_note": "记得点菌汤锅底",
                    "cited_record_ids": [str(rec_id)],
                    "has_unrecorded_gap": False,
                    "alternative_perspectives": [],
                    "actionable_suggestions": ["周末去吃潮汕牛肉清汤锅吧！"],
                    "disclaimer": None,
                },
                ensure_ascii=False,
            )
        else:
            # summarize_thread: plain text (<250 chars Chinese rolling summary, no JSON wrapper)
            payload_json = "老周近期与用户聚餐频繁，明确不能吃辣偏爱清汤锅底，状态放松。"

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": payload_json}}],
                "usage": {"prompt_tokens": 256, "completion_tokens": 64},
            },
        )

    mock_transport = httpx.MockTransport(_dual_vllm_handler)
    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = mock_transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_async_client)

    settings = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora",
        ai_fallback_provider="none",
        lora_base_url="http://127.0.0.1:8009/v1",
        lora_extract_base_url="http://127.0.0.1:8008/v1",
        lora_api_key="sk-local-vllm",
        kek_hex="ab" * 32,
        jwt_secret="z" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    gw: ModelGatewayPort = ModelGateway(settings)
    assert isinstance(gw, ModelGateway)
    scope = UserScope(new_id())
    photo_bytes = b"RIFF\x10\x00\x00\x00WEBPVP8 synthetic-hotpot-webp"
    expected_b64 = base64.b64encode(photo_bytes).decode("ascii")
    expected_data_uri = f"data:image/webp;base64,{expected_b64}"

    # 1. parse_screenshot -> :8008 + mw-extract-safety-lora-v2 + image_url data URI
    parsed_shot = await gw.parse_screenshot(
        scope=scope,
        image_bytes=photo_bytes,
        mime_type="image/webp",
        target_person_name="老周",
    )
    assert parsed_shot.image_kind == "lifestyle_photo"
    assert parsed_shot.detected_location == "成都蜀九香火锅"
    url_1, body_1 = recorded_http[-1]
    assert url_1 == "http://127.0.0.1:8008/v1/chat/completions"
    assert body_1["model"] == "mw-extract-safety-lora-v2"
    assert body_1["response_format"]["type"] == "json_schema"
    msg_1_content = body_1["messages"][-1]["content"]
    assert msg_1_content[0] == {"type": "image_url", "image_url": {"url": expected_data_uri}}

    # 2. extract_record WITH media_bytes -> :8008 + mw-extract-safety-lora-v2 + image_url data URI
    ext_out, _, ext_profile = await gw.extract_record(
        scope=scope,
        payload=ExtractRecordInput(
            text="老周嘴硬说能吃微辣，结果全程只捞清汤碗",
            current_date="2026-12-24",
            route_mode="current",
            scoped_person_id=person_id,
            scoped_person_tier=Tier.GOLD,
            input_source="image",
            known_persons=[
                KnownPersonRef(person_id=person_id, display_name="老周", tier=Tier.GOLD)
            ],
        ),
        media_bytes=photo_bytes,
        media_mime_type="image/webp",
    )
    assert ext_profile == "lora:mw-extract-safety-lora-v2"
    assert len(ext_out.facts) == 1
    assert ext_out.facts[0].fact_type is FactType.TABOO
    url_2, body_2 = recorded_http[-1]
    assert url_2 == "http://127.0.0.1:8008/v1/chat/completions"
    assert body_2["model"] == "mw-extract-safety-lora-v2"
    msg_2_content = body_2["messages"][-1]["content"]
    assert isinstance(msg_2_content, list)
    assert msg_2_content[0] == {"type": "image_url", "image_url": {"url": expected_data_uri}}
    assert msg_2_content[1]["type"] == "text"
    assert "老周嘴硬" in msg_2_content[1]["text"]

    # 3. extract_record WITHOUT media_bytes -> :8008 + pure string user content (no image_url)
    await gw.extract_record(
        scope=scope,
        payload=ExtractRecordInput(
            text="老周下周四出差去上海",
            current_date="2026-12-24",
            scoped_person_id=person_id,
            known_persons=[
                KnownPersonRef(person_id=person_id, display_name="老周", tier=Tier.GOLD)
            ],
        ),
    )
    url_2b, body_2b = recorded_http[-1]
    assert url_2b == "http://127.0.0.1:8008/v1/chat/completions"
    assert isinstance(body_2b["messages"][-1]["content"], str)

    # 4. consolidate_memory -> :8008
    cons_out, _, cons_profile = await gw.consolidate_memory(
        scope=scope,
        payload=ConsolidateMemoryInput(
            person_name="老周",
            current_timestamp="2026-12-24T12:00:00Z",
            candidate_slot_key="career::employer",
            indexed_existing_facts="[0] (career::employer) 在旧厂做研发",
            new_fact_candidate="入职新公司做架构",
        ),
    )
    assert cons_out.action == "supersede"
    assert cons_profile == "lora:mw-extract-safety-lora-v2"
    url_3, body_3 = recorded_http[-1]
    assert url_3 == "http://127.0.0.1:8008/v1/chat/completions"
    assert body_3["model"] == "mw-extract-safety-lora-v2"

    # 5. safety_classify -> :8008
    safety_out = await gw.classify_safety(scope=scope, text="今天顺便记一下老周聚餐")
    assert safety_out.category.value == "normal"
    url_4, body_4 = recorded_http[-1]
    assert url_4 == "http://127.0.0.1:8008/v1/chat/completions"
    assert body_4["model"] == "mw-extract-safety-lora-v2"

    # 6. summarize_thread -> :8008 (plain text, NO response_format JSON wrapper)
    summary_text = await gw.summarize_thread(
        scope=scope,
        person_name="老周",
        previous_summary=None,
        turns_text="user: 老周能吃辣吗？\nassistant: 他吃不了辣，只捞清汤。",
    )
    assert "不能吃辣" in summary_text
    url_5, body_5 = recorded_http[-1]
    assert url_5 == "http://127.0.0.1:8008/v1/chat/completions"
    assert body_5["model"] == "mw-extract-safety-lora-v2"
    assert "response_format" not in body_5

    # 7. Organ-2 ask_relationship -> :8009 (lora_base_url) + mw-cupid-dpo-lora
    chat_out, _, chat_profile = await gw.generate_companion_reply(
        scope=scope,
        payload=CompanionChatInput(
            person_id=person_id,
            person_name="老周",
            tier=Tier.GOLD,
            confirmed_facts=[
                ContextFactItem(
                    record_id=rec_id,
                    fact_id=new_id(),
                    fact_type=FactType.TABOO,
                    content="吃鸳鸯火锅只捞清汤，吃不了辣",
                )
            ],
            user_message="周末请老周吃饭点什么锅底？",
        ),
    )
    assert chat_profile == "lora:mw-cupid-dpo-lora"
    assert "清汤" in chat_out.reply_text
    url_6, body_6 = recorded_http[-1]
    assert url_6 == "http://127.0.0.1:8009/v1/chat/completions"
    assert body_6["model"] == "mw-cupid-dpo-lora"


@pytest.mark.asyncio
async def test_gateway_reuses_lora_base_url_when_lora_extract_base_url_is_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit_urls: list[str] = []

    async def _single_port_handler(request: httpx.Request) -> httpx.Response:
        hit_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "category": "normal",
                                    "is_hyperbole_or_joke": False,
                                    "rationale_code": "normal",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 32, "completion_tokens": 12},
            },
        )

    mock_transport = httpx.MockTransport(_single_port_handler)
    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = mock_transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_async_client)

    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="lora",
        lora_base_url="http://127.0.0.1:8009/v1",
        lora_extract_base_url="   ",
    )
    assert settings.lora_extract_base_url == "   "
    gw = ModelGateway(settings)
    await gw.classify_safety(scope=UserScope(new_id()), text="普通文本")
    assert hit_urls == ["http://127.0.0.1:8009/v1/chat/completions"]


@pytest.mark.asyncio
async def test_fake_adapter_deterministic_multimodal_parse_and_extract() -> None:
    fake = FakeAdapter()
    gw = ModelGateway(
        Settings(_env_file=None, environment="test", ai_primary_provider="fake"),
        adapters={"fake": fake},
    )
    scope = UserScope(new_id())
    person_id = new_id()

    # 1. Lifestyle photo synthetic bytes
    photo_parsed = await gw.parse_screenshot(
        scope=scope,
        image_bytes="[LIFESTYLE_PHOTO] 2026-08-22 @成都鸳鸯锅 双人鸳鸯火锅餐桌，清汤侧放着抽纸".encode(),
        mime_type="image/webp",
        target_person_name="老周",
    )
    assert photo_parsed.image_kind == "lifestyle_photo"
    assert photo_parsed.bubbles == []
    assert "鸳鸯火锅" in photo_parsed.visual_summary
    assert photo_parsed.detected_date == "2026-08-22"
    assert photo_parsed.detected_location == "成都鸳鸯锅"

    # 2. Documentary receipt synthetic bytes
    receipt_parsed = await gw.parse_screenshot(
        scope=scope,
        image_bytes="[DOCUMENTARY_RECEIPT] 2026-11-20 电子回单 转账金额 ¥1850.00 备注：合租水电分摊".encode(),
        mime_type="image/png",
        target_person_name="林溪",
    )
    assert receipt_parsed.image_kind == "documentary_receipt"
    assert receipt_parsed.bubbles == []
    assert "1850.00" in receipt_parsed.ocr_text
    assert receipt_parsed.detected_date == "2026-11-20"

    # 3. Ticket stub synthetic bytes
    ticket_parsed = await gw.parse_screenshot(
        scope=scope,
        image_bytes="[TICKET_STUB] 2026-10-03 @成都非遗博览园 草莓音乐节演出票根".encode(),
        mime_type="image/jpeg",
        target_person_name="阿宁",
    )
    assert ticket_parsed.image_kind == "ticket_stub"
    assert ticket_parsed.bubbles == []
    assert ticket_parsed.detected_date == "2026-10-03"
    assert ticket_parsed.detected_location == "成都非遗博览园"

    # 4. Multimodal extract_record records forwarded media_bytes & media_mime_type
    raw_ticket_bytes = "[DOCUMENTARY_RECEIPT] 外卖小票备注：老周严重花生过敏不能吃花生".encode()
    ext_out, _, _ = await gw.extract_record(
        scope=scope,
        payload=ExtractRecordInput(
            text="聚餐外卖单留档",
            current_date="2026-12-24",
            route_mode="current",
            scoped_person_id=person_id,
            input_source="image",
            known_persons=[
                KnownPersonRef(person_id=person_id, display_name="老周", tier=Tier.GOLD)
            ],
        ),
        media_bytes=raw_ticket_bytes,
        media_mime_type="image/webp",
    )
    last_req = fake.recorded_requests[-1]
    assert last_req.media_bytes == raw_ticket_bytes
    assert last_req.media_mime_type == "image/webp"
    assert any(f.fact_type is FactType.TABOO and "花生" in f.content for f in ext_out.facts)


def test_prearchive_prompts_render_multimodal_instructions() -> None:
    reg = PromptRegistry()
    shot_rendered = reg.render("parse_screenshot", target_person_name="老周")
    assert shot_rendered.version == "1.0.0"
    for kind in ("chat_screenshot", "lifestyle_photo", "documentary_receipt", "ticket_stub"):
        assert kind in shot_rendered.rendered_text
    assert "visual_summary" in shot_rendered.rendered_text
    assert "ocr_text" in shot_rendered.rendered_text

    ext_rendered = reg.render(
        "extract_record",
        current_date="2026-12-24",
        route_mode="current",
        input_source="image",
        scoped_person_id="01931b2c-4d5e-7000-8000-000000000001",
        scoped_person_tier="gold",
        known_persons_json=[],
        user_input="老周嘴硬吃不了辣全捞清汤",
    )
    assert ext_rendered.version == "2.0.0"
    assert (
        "lifestyle_photo" in ext_rendered.rendered_text or "实拍照片" in ext_rendered.rendered_text
    )
    assert (
        "documentary_receipt" in ext_rendered.rendered_text or "凭证" in ext_rendered.rendered_text
    )
