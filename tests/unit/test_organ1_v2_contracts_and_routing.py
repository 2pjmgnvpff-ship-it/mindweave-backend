"""TDD unit tests for Organ-1 v2 `ExtractRecordOutput` contracts, `extract_record@2.0.0`, and `ModelGateway` routing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from pydantic import ValidationError

from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.adapters.gemini import GeminiAdapter
from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.gateway import ModelGateway, load_routing_config
from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ConsolidateMemoryInput,
    ContextFactItem,
    DreamPeerCardInput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordInput,
    ExtractRecordOutput,
    ReminderRecurrenceLiteral,
    TranscribeInput,
    format_extract_calendar_context,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.shared.enums import FactType, Polarity, SourceSpeaker, Tier
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_extract_record_output_v2_contracts_defaults_and_extra_forbid() -> None:
    assert set(get_args(ReminderRecurrenceLiteral)) == {"none", "once", "yearly"}

    # Backward-compatible defaults on ExtractedPersonCandidate
    default_cand = ExtractedPersonCandidate(mention="阿哲")
    assert default_cand.suggested_tier is Tier.CRYSTAL
    assert default_cand.suggested_role_tag == ""

    silver_cand = ExtractedPersonCandidate(
        mention="周总监",
        is_new_person=True,
        suggested_tier=Tier.SILVER,
        suggested_role_tag="部门总监",
    )
    assert silver_cand.suggested_tier is Tier.SILVER
    assert silver_cand.suggested_role_tag == "部门总监"

    journal = ExtractedPersonJournal(
        person_mention="陈默",
        card_title="给阿哲筹备生日黑胶",
        journal_body="刚和陈默通电话商量一月十五号给阿哲庆生凑钱买坂本龙一首版黑胶，他说当天自带瑰夏手冲豆。",
    )
    assert journal.person_id is None
    assert journal.card_title == "给阿哲筹备生日黑胶"

    # Backward-compatible default person_journals=[] on ExtractRecordOutput
    empty_out = ExtractRecordOutput()
    assert empty_out.person_journals == []

    full_out = ExtractRecordOutput(
        needs_disambiguation=True,
        suggest_new_persons=["陈默", "阿哲"],
        persons=[default_cand, silver_cand],
        person_journals=[journal],
    )
    assert len(full_out.person_journals) == 1
    assert full_out.person_journals[0].person_mention == "陈默"

    # extra="forbid" strictly enforced across all v2 contract models
    with pytest.raises(ValidationError):
        ExtractedPersonCandidate.model_validate({"mention": "阿哲", "unexpected": 1})
    with pytest.raises(ValidationError):
        ExtractedPersonJournal.model_validate(
            {"person_mention": "阿哲", "journal_body": "正文", "extra_key": True}
        )
    with pytest.raises(ValidationError):
        ExtractedFactItem.model_validate(
            {
                "person_mention": "阿哲",
                "fact_type": "event",
                "content": "一起吃火锅",
                "unknown_flag": True,
            }
        )
    with pytest.raises(ValidationError):
        ExtractRecordOutput.model_validate({"person_journals": [], "rogue_field": "x"})


def test_extracted_fact_item_model_fields_set_distinguishes_llm_json_from_legacy_stub() -> None:
    # 1. Explicit LLM JSON with should_remind=False on FactType.DATE MUST stay False / "none"
    from_llm_past = ExtractedFactItem.model_validate_json(
        '{"person_mention":"阿哲","fact_type":"date","content":"去年1月15日陪阿哲过生日",'
        '"trigger_date":"2026-01-15","should_remind":false,"reminder_recurrence":"yearly"}'
    )
    assert from_llm_past.should_remind is False
    assert from_llm_past.reminder_recurrence == "none"
    assert "should_remind" in from_llm_past.model_fields_set

    # 2. Explicit LLM JSON for cross-person birthday prep ("once" even with "生日" in content and FactType.DATE)
    from_llm_cross_person = ExtractedFactItem.model_validate_json(
        '{"person_mention":"陈默","fact_type":"date","content":"1月15日一起给阿哲过生日带瑰夏手冲",'
        '"trigger_date":"2027-01-15","should_remind":true,"reminder_recurrence":"once"}'
    )
    assert from_llm_cross_person.should_remind is True
    assert from_llm_cross_person.reminder_recurrence == "once"
    assert "should_remind" in from_llm_cross_person.model_fields_set
    assert "reminder_recurrence" in from_llm_cross_person.model_fields_set

    # 3. Explicit should_remind=True with reminder_recurrence="none" normalizes recurrence to "once"
    from_llm_true_none = ExtractedFactItem.model_validate_json(
        '{"person_mention":"小鹿","fact_type":"promise","content":"下周六一起去livehouse",'
        '"trigger_date":"2027-01-09","should_remind":true,"reminder_recurrence":"none"}'
    )
    assert from_llm_true_none.should_remind is True
    assert from_llm_true_none.reminder_recurrence == "once"

    # 4. Legacy Python test stub omitting should_remind/reminder_recurrence keeps backward-compat defaults
    legacy_date_stub = ExtractedFactItem(
        person_mention="阿哲",
        fact_type=FactType.DATE,
        content="阿哲每年1月15日过生日",
        trigger_date="2027-01-15",
    )
    assert legacy_date_stub.should_remind is True
    assert legacy_date_stub.reminder_recurrence == "yearly"

    legacy_lunar_stub = ExtractedFactItem(
        person_mention="外婆",
        fact_type=FactType.DATE,
        content="外婆农历腊月初八过生日",
        is_lunar=True,
        lunar_month=12,
        lunar_day=8,
    )
    assert legacy_lunar_stub.should_remind is True
    assert legacy_lunar_stub.reminder_recurrence == "yearly"

    legacy_promise_stub = ExtractedFactItem(
        person_mention="小鹿",
        fact_type=FactType.PROMISE,
        content="答应周六帮小鹿搬家",
        trigger_date="2027-01-09",
    )
    assert legacy_promise_stub.should_remind is True
    assert legacy_promise_stub.reminder_recurrence == "once"

    # Unanchored legacy PROMISE (social pleasantry without date) and legacy EVENT stay False / "none"
    legacy_unanchored = ExtractedFactItem(
        person_mention="阿哲",
        fact_type=FactType.PROMISE,
        content="改天请你吃饭",
    )
    assert legacy_unanchored.should_remind is False
    assert legacy_unanchored.reminder_recurrence == "none"

    legacy_event = ExtractedFactItem(
        person_mention="阿哲",
        fact_type=FactType.EVENT,
        polarity=Polarity.POSITIVE,
        source_speaker=SourceSpeaker.NARRATOR,
        content="今晚和阿哲在街头吃烧烤",
        trigger_date="2027-01-01",
    )
    assert legacy_event.should_remind is False
    assert legacy_event.reminder_recurrence == "none"

    # Legacy Python stubs MUST NOT pollute model_fields_set with should_remind/reminder_recurrence,
    # even when subsequently wrapped/re-validated inside ExtractRecordOutput(facts=[...])!
    assert "should_remind" not in legacy_date_stub.model_fields_set
    assert "reminder_recurrence" not in legacy_date_stub.model_fields_set
    wrapped_date = ExtractRecordOutput(facts=[legacy_date_stub])
    assert "should_remind" not in wrapped_date.facts[0].model_fields_set
    assert "reminder_recurrence" not in wrapped_date.facts[0].model_fields_set

    wrapped_event = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="小鹿",
                fact_type=FactType.EVENT,
                content="下周六去大理",
                trigger_date="2027-01-09",
            )
        ]
    )
    assert "should_remind" not in wrapped_event.facts[0].model_fields_set
    assert "reminder_recurrence" not in wrapped_event.facts[0].model_fields_set


def test_extract_record_prompt_v2_specifies_tiers_journals_recurrence_and_bans_yindun() -> None:
    reg = PromptRegistry()
    tmpl = reg.get("extract_record")
    assert tmpl.version == "2.0.0"

    rendered = reg.render(
        "extract_record",
        current_date="2027-01-01",
        route_mode="global",
        input_source="voice",
        scoped_person_id=None,
        scoped_person_tier=None,
        known_persons_json=[],
        user_input="刚跟陈默商量一月十五号给阿哲过生日买黑胶。",
    )
    assert rendered.version_tag == "extract_record@2.0.0"
    body = rendered.rendered_text
    assert "suggested_tier" in body
    assert "suggested_role_tag" in body
    assert "person_journals" in body
    assert "card_title" in body
    assert "journal_body" in body
    assert "should_remind" in body
    assert "reminder_recurrence" in body
    assert "yearly" in body and "once" in body and "none" in body
    assert "银箭" in body
    assert "\u94f6\u76fe" not in body

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "MINDWEAVE_GEMINI_EXTRACT_MODEL=gemini-3-flash-preview" in env_example
    assert "MINDWEAVE_LORA_EXTRACT_MODEL=mw-extract-safety-lora-v2" in env_example

    deploy_sh = (REPO_ROOT / "scripts" / "deploy_cloudrun.sh").read_text(encoding="utf-8")
    assert "MINDWEAVE_GEMINI_EXTRACT_MODEL" in deploy_sh
    assert "MINDWEAVE_LORA_EXTRACT_BASE_URL" in deploy_sh


def test_settings_guardrails_for_lora_extract_and_gemini_extract_model() -> None:
    s = Settings(_env_file=None, environment="test")
    assert s.gemini_extract_model == "gemini-3-flash-preview"
    assert s.lora_extract_model == "mw-extract-safety-lora-v2"

    strong_kek = "ab" * 32
    strong_jwt = "x" * 40

    # Deployed env with ai_primary_provider="lora_extract" requires lora_extract_base_url (NOT lora_base_url)
    with pytest.raises(ValidationError, match="lora_extract_base_url"):
        Settings(
            _env_file=None,
            environment="prod",
            ai_primary_provider="lora_extract",
            ai_fallback_provider="gemini",
            gemini_paid_tier_acknowledged=True,
            lora_extract_base_url="   ",
            lora_base_url="",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
            allow_local_blob_storage_in_prod=True,
        )

    hybrid_prod = Settings(
        _env_file=None,
        environment="prod",
        ai_primary_provider="lora_extract",
        ai_fallback_provider="gemini",
        gemini_paid_tier_acknowledged=True,
        lora_extract_base_url="https://colab-organ1-vllm.example.com/v1",
        lora_base_url="",
        kek_hex=strong_kek,
        jwt_secret=strong_jwt,
        allow_local_blob_storage_in_prod=True,
    )
    assert hybrid_prod.ai_primary_provider == "lora_extract"
    assert hybrid_prod.lora_base_url == ""


@pytest.mark.asyncio
async def test_gateway_resolves_gemini_extract_model_and_hybrid_lora_extract_in_prod() -> None:
    routing = load_routing_config()
    assert routing.tasks["extract_record"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["consolidate_memory"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["extract_record"].models["lora"] == "mw-extract-safety-lora-v2"
    assert routing.tasks["consolidate_memory"].models["lora"] == "mw-extract-safety-lora-v2"
    assert routing.tasks["safety_classify"].models["gemini"] == "gemini-3.5-flash-lite"
    assert routing.tasks["summarize_thread"].models["gemini"] == "gemini-3.5-flash-lite"

    default_gw = ModelGateway(Settings(_env_file=None, environment="test"))
    assert default_gw._resolve_model("extract_record", "gemini") == "gemini-3-flash-preview"
    assert default_gw._resolve_model("consolidate_memory", "gemini") == "gemini-3-flash-preview"
    assert default_gw._resolve_model("safety_classify", "gemini") == "gemini-3.5-flash-lite"
    assert default_gw._resolve_model("summarize_thread", "gemini") == "gemini-3.5-flash-lite"
    assert (
        default_gw._resolve_model("extract_record", "lora_extract") == "mw-extract-safety-lora-v2"
    )
    assert default_gw._resolve_model("extract_record", "lora") == "mw-extract-safety-lora-v2"

    # End-to-end hybrid Organ-1 vLLM (`lora_extract` :8008) + Gemini (`transcribe` & Organ-2 Cupid)
    organ1_calls: list[dict[str, Any]] = []
    gemini_calls: list[dict[str, Any]] = []
    rec_id = new_id()
    person_id = new_id()
    proxy_token = "proxy_standin_" + ("q" * 206)

    async def _organ1_vllm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        organ1_calls.append(body)
        schema_name = str(body.get("response_format", {}).get("json_schema", {}).get("name", ""))
        if "ExtractRecordOutput" in schema_name:
            content = json.dumps(
                {
                    "safety_flag": "normal",
                    "crisis_flag": False,
                    "is_venting_or_irony": False,
                    "needs_disambiguation": True,
                    "scoped_person_locked": False,
                    "suggest_new_person": "陈默",
                    "suggest_new_persons": ["陈默", "阿哲"],
                    "persons": [
                        {
                            "mention": "陈默",
                            "matched_person_id": None,
                            "candidate_person_ids": [],
                            "confidence": 0.96,
                            "is_new_person": True,
                            "suggested_tier": "crystal",
                            "suggested_role_tag": "咖啡同好",
                        },
                        {
                            "mention": "阿哲",
                            "matched_person_id": None,
                            "candidate_person_ids": [],
                            "confidence": 0.97,
                            "is_new_person": True,
                            "suggested_tier": "crystal",
                            "suggested_role_tag": "老友",
                        },
                    ],
                    "person_journals": [
                        {
                            "person_mention": "陈默",
                            "person_id": None,
                            "card_title": "商量给阿哲买生日黑胶",
                            "journal_body": "刚跟陈默（[PHONE_1]）通电话商量一月十五号给阿哲庆生，他自带瑰夏手冲豆。",
                        },
                        {
                            "person_mention": "阿哲",
                            "person_id": None,
                            "card_title": "一月十五号生日惊喜",
                            "journal_body": "准备在一月十五号阿哲生日那天送他一张坂本龙一的首版黑胶。",
                        },
                    ],
                    "facts": [
                        {
                            "person_mention": "陈默",
                            "person_id": None,
                            "fact_type": "promise",
                            "polarity": "positive",
                            "time_status": "current",
                            "source_speaker": "narrator",
                            "title": "阿哲生日聚会自带瑰夏",
                            "content": "约好1月15日阿哲生日聚会那天自带刚烘好的瑰夏手冲咖啡豆",
                            "trigger_date": "2027-01-15",
                            "should_remind": True,
                            "reminder_recurrence": "once",
                            "confidence": 0.95,
                        },
                        {
                            "person_mention": "阿哲",
                            "person_id": None,
                            "fact_type": "date",
                            "polarity": "neutral",
                            "time_status": "current",
                            "source_speaker": "narrator",
                            "title": "阿哲生日",
                            "content": "每年1月15日过生日",
                            "trigger_date": "2027-01-15",
                            "should_remind": True,
                            "reminder_recurrence": "yearly",
                            "confidence": 0.98,
                        },
                    ],
                },
                ensure_ascii=False,
            )
        elif "ConsolidateMemoryOutput" in schema_name:
            content = json.dumps(
                {
                    "action": "add",
                    "slot_key": None,
                    "superseded_indices": [],
                    "dietary_conflict_indices": [],
                    "valid_at_iso": "2027-01-01",
                    "reason": "新增独立事实。",
                },
                ensure_ascii=False,
            )
        elif "SafetyClassifyOutput" in schema_name:
            content = json.dumps(
                {"category": "normal", "is_hyperbole_or_joke": False, "rationale_code": "normal"},
                ensure_ascii=False,
            )
        else:
            content = "陈默与我商量阿哲1月15日生日礼物并准备自带瑰夏手冲豆。"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 320, "completion_tokens": 96},
            },
        )

    async def _gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        gemini_calls.append(body)
        if body.get("stream") is True:
            reply_json = json.dumps(
                {
                    "safety_flag": "normal",
                    "reply_text": f"陈默答应1月15号自带瑰夏手冲豆 [rec_{rec_id}]，不用重复买豆子啦。",
                    "whisper_note": None,
                    "cited_record_ids": [str(rec_id)],
                    "has_unrecorded_gap": False,
                    "alternative_perspectives": [],
                    "actionable_suggestions": ["问问陈默带哪支产区的瑰夏"],
                    "disclaimer": None,
                },
                ensure_ascii=False,
            )
            sse = f"data: {json.dumps({'choices': [{'delta': {'content': reply_json}}]}, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        msg_str = json.dumps(body.get("messages", []), ensure_ascii=False)
        if "audio" in msg_str or "transcribe" in msg_str.lower() or "raw_transcript" in msg_str:
            out_str = json.dumps(
                {
                    "raw_transcript": "刚跟陈默通电话商量一月十五号给阿哲过生日",
                    "corrected_transcript": "刚跟陈默通电话商量一月十五号给阿哲过生日",
                    "duration_ms": 4100,
                    "segments": [],
                },
                ensure_ascii=False,
            )
        elif "surface_persona" in msg_str or "DreamPeerCard" in msg_str:
            out_str = json.dumps(
                {
                    "surface_persona": "靠谱细腻的咖啡搭子",
                    "behavioral_contrasts": [],
                    "unspoken_needs": [],
                    "landmines": [],
                    "source_cursor_seq": 2,
                },
                ensure_ascii=False,
            )
        else:
            out_str = json.dumps(
                {
                    "safety_flag": "normal",
                    "reply_text": f"陈默答应1月15号自带瑰夏手冲豆 [rec_{rec_id}]，不用重复买豆子啦。",
                    "whisper_note": None,
                    "cited_record_ids": [str(rec_id)],
                    "has_unrecorded_gap": False,
                    "alternative_perspectives": [],
                    "actionable_suggestions": ["问问陈默带哪支产区的瑰夏"],
                    "disclaimer": None,
                },
                ensure_ascii=False,
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": out_str}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 80},
            },
        )

    for primary_mode in ("lora_extract", "lora"):
        organ1_calls.clear()
        gemini_calls.clear()
        hybrid_settings = Settings(
            _env_file=None,
            environment="prod",
            ai_primary_provider=primary_mode,
            ai_fallback_provider="gemini",
            gemini_api_key=proxy_token,
            gemini_paid_tier_acknowledged=True,
            lora_extract_base_url="http://127.0.0.1:8008/v1",
            lora_base_url="",
            lora_api_key="sk-organ1-v2",
            kek_hex="cd" * 32,
            jwt_secret="y" * 40,
            allow_local_blob_storage_in_prod=True,
        )
        gw = ModelGateway(
            hybrid_settings,
            adapters={
                "lora_extract": OpenAICompatibleAdapter(
                    provider_name="lora_extract",
                    api_key="sk-organ1-v2",
                    base_url="http://127.0.0.1:8008/v1",
                    default_model=hybrid_settings.lora_extract_model,
                    transport=httpx.MockTransport(_organ1_vllm_handler),
                ),
                "gemini": GeminiAdapter(
                    api_key=proxy_token,
                    fallback_models=hybrid_settings.gemini_fallback_models,
                    transport=httpx.MockTransport(_gemini_handler),
                ),
            },
        )
        scope = UserScope(new_id())

        # Organ-1 tasks -> lora_extract (:8008) with mw-extract-safety-lora-v2
        ext_out, prompt_ver, model_prof = await gw.extract_record(
            scope=scope,
            payload=ExtractRecordInput(
                text="刚跟陈默（13812345678）通电话商量一月十五号给阿哲过生日买坂本龙一黑胶，他自带瑰夏手冲豆。",
                current_date="2027-01-01",
                input_source="voice",
                known_persons=[],
            ),
        )
        assert prompt_ver == "extract_record@2.0.0"
        assert "mw-extract-safety-lora-v2" in model_prof
        assert len(organ1_calls) == 1
        assert organ1_calls[-1]["model"] == "mw-extract-safety-lora-v2"
        assert len(gemini_calls) == 0
        # PII Vault token inside journal_body is cleanly rehydrated
        assert "13812345678" in ext_out.person_journals[0].journal_body
        assert "[PHONE_1]" not in ext_out.person_journals[0].journal_body
        assert ext_out.facts[0].reminder_recurrence == "once"
        assert ext_out.facts[1].reminder_recurrence == "yearly"

        await gw.consolidate_memory(
            scope=scope,
            payload=ConsolidateMemoryInput(
                person_name="陈默",
                current_timestamp="2027-01-01T12:00:00Z",
                candidate_slot_key=None,
                indexed_existing_facts="",
                new_fact_candidate="喜欢瑰夏手冲",
            ),
        )
        await gw.classify_safety(scope=scope, text="今天和陈默喝手冲咖啡")
        summary = await gw.summarize_thread(
            scope=scope,
            person_name="陈默",
            previous_summary=None,
            turns_text="user: 陈默带什么豆子？\nassistant: 他带瑰夏手冲豆。",
        )
        assert "瑰夏" in summary
        assert len(organ1_calls) == 4
        assert len(gemini_calls) == 0

        # Non-Organ-1 tasks -> skip lora_extract & empty lora, route cleanly to gemini with 0 breaker failures!
        asr_out = await gw.transcribe(
            scope=scope,
            payload=TranscribeInput(audio_bytes=b"FAKE_WAV", mime_type="audio/wav"),
        )
        assert "陈默" in asr_out.corrected_transcript
        assert len(organ1_calls) == 4
        assert len(gemini_calls) == 1

        chat_payload = CompanionChatInput(
            person_id=person_id,
            person_name="陈默",
            tier=Tier.CRYSTAL,
            confirmed_facts=[
                ContextFactItem(
                    record_id=rec_id,
                    fact_id=new_id(),
                    fact_type=FactType.PROMISE,
                    content="1月15日阿哲生日聚会自带瑰夏手冲豆",
                )
            ],
            user_message="陈默那天带什么咖啡豆来着？",
        )
        chat_out, _, chat_prof = await gw.generate_companion_reply(
            scope=scope,
            payload=chat_payload,
        )
        assert chat_prof == "gemini:gemini-3-flash-preview"
        assert "瑰夏" in chat_out.reply_text

        stream_chunks = [
            c async for c in gw.stream_companion_reply(scope=scope, payload=chat_payload)
        ]
        assert "瑰夏" in "".join(stream_chunks)

        _, _, dream_prof = await gw.dream_peer_card(
            scope=scope,
            payload=DreamPeerCardInput(
                person_name="陈默",
                tier=Tier.CRYSTAL,
                source_cursor_seq=2,
                first_hand_records=f"[rec_{rec_id}] 1月15日自带瑰夏手冲豆",
            ),
        )
        assert dream_prof.startswith("gemini:")
        assert len(organ1_calls) == 4
        assert len(gemini_calls) == 4
        assert gw.get_circuit_breaker("lora")._consecutive_failures == 0
        assert gw.get_circuit_breaker("lora_extract")._consecutive_failures == 0


@pytest.mark.asyncio
async def test_gateway_primary_lora_extract_routes_non_organ1_to_organ2_lora_when_configured() -> (
    None
):
    organ1_calls: list[dict[str, Any]] = []
    organ2_calls: list[dict[str, Any]] = []
    rec_id = new_id()
    person_id = new_id()

    async def _organ1_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        organ1_calls.append(body)
        content = json.dumps(
            {
                "safety_flag": "normal",
                "crisis_flag": False,
                "is_venting_or_irony": False,
                "needs_disambiguation": False,
                "scoped_person_locked": True,
                "suggest_new_person": None,
                "suggest_new_persons": [],
                "persons": [],
                "person_journals": [
                    {
                        "person_mention": "阿哲",
                        "person_id": str(person_id),
                        "card_title": "生日约定",
                        "journal_body": "阿哲每年一月十五号过生日。",
                    }
                ],
                "facts": [
                    {
                        "person_mention": "阿哲",
                        "person_id": str(person_id),
                        "fact_type": "date",
                        "polarity": "neutral",
                        "time_status": "current",
                        "source_speaker": "narrator",
                        "title": "阿哲生日",
                        "content": "每年1月15日过生日",
                        "trigger_date": "2027-01-15",
                        "should_remind": True,
                        "reminder_recurrence": "yearly",
                        "confidence": 0.98,
                    }
                ],
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 64},
            },
        )

    async def _organ2_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        organ2_calls.append(body)
        schema_name = str(body.get("response_format", {}).get("json_schema", {}).get("name", ""))
        if "DreamPeerCard" in schema_name:
            content = json.dumps(
                {
                    "surface_persona": "重情义的老友",
                    "behavioral_contrasts": [],
                    "unspoken_needs": [],
                    "landmines": [],
                    "source_cursor_seq": 2,
                },
                ensure_ascii=False,
            )
        else:
            content = json.dumps(
                {
                    "safety_flag": "normal",
                    "reply_text": f"阿哲1月15号过生日 [rec_{rec_id}]，可以提前订那张首版黑胶。",
                    "whisper_note": None,
                    "cited_record_ids": [str(rec_id)],
                    "has_unrecorded_gap": False,
                    "alternative_perspectives": [],
                    "actionable_suggestions": ["提前一周问问阿哲当天有没有空"],
                    "disclaimer": None,
                },
                ensure_ascii=False,
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 72},
            },
        )

    dual_settings = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora_extract",
        ai_fallback_provider="none",
        lora_extract_base_url="http://127.0.0.1:8008/v1",
        lora_base_url="http://127.0.0.1:8009/v1",
        lora_api_key="sk-dual-vllm",
        kek_hex="ef" * 32,
        jwt_secret="z" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    gw = ModelGateway(
        dual_settings,
        adapters={
            "lora_extract": OpenAICompatibleAdapter(
                provider_name="lora_extract",
                api_key="sk-dual-vllm",
                base_url="http://127.0.0.1:8008/v1",
                default_model=dual_settings.lora_extract_model,
                transport=httpx.MockTransport(_organ1_handler),
            ),
            "lora": OpenAICompatibleAdapter(
                provider_name="lora",
                api_key="sk-dual-vllm",
                base_url="http://127.0.0.1:8009/v1",
                default_model=dual_settings.lora_cupid_model,
                transport=httpx.MockTransport(_organ2_handler),
            ),
        },
    )
    scope = UserScope(new_id())

    assert gw._provider_chain_for_task("extract_record") == ["lora_extract"]
    assert gw._provider_chain_for_task("ask_relationship") == ["lora"]
    assert gw._provider_chain_for_task("ask_global_circle") == ["lora"]
    assert gw._provider_chain_for_task("dream_peer_card") == ["lora"]

    _, _, ext_prof = await gw.extract_record(
        scope=scope,
        payload=ExtractRecordInput(
            text="阿哲每年1月15日过生日",
            current_date="2027-01-01",
            scoped_person_id=person_id,
            known_persons=[],
        ),
    )
    assert ext_prof == "lora_extract:mw-extract-safety-lora-v2"
    assert len(organ1_calls) == 1
    assert len(organ2_calls) == 0

    rel_out, _, rel_prof = await gw.generate_companion_reply(
        scope=scope,
        payload=CompanionChatInput(
            person_id=person_id,
            person_name="阿哲",
            tier=Tier.CRYSTAL,
            confirmed_facts=[
                ContextFactItem(
                    record_id=rec_id,
                    fact_id=new_id(),
                    fact_type=FactType.DATE,
                    content="每年1月15日过生日",
                )
            ],
            user_message="阿哲什么时候过生日？",
        ),
    )
    assert rel_prof == "lora:mw-cupid-dpo-lora"
    assert "1月15" in rel_out.reply_text

    global_out, _, global_prof = await gw.generate_companion_reply(
        scope=scope,
        payload=CompanionChatInput(
            person_id=person_id,
            person_name="全局友圈",
            tier=Tier.CRYSTAL,
            is_global_scope=True,
            confirmed_facts=[
                ContextFactItem(
                    record_id=rec_id,
                    fact_id=new_id(),
                    fact_type=FactType.DATE,
                    content="【阿哲】每年1月15日过生日",
                )
            ],
            user_message="一月份有谁过生日？",
        ),
        is_global_scope=True,
    )
    assert global_prof == "lora:mw-cupid-dpo-lora"
    assert "1月15" in global_out.reply_text

    _, _, dream_prof = await gw.dream_peer_card(
        scope=scope,
        payload=DreamPeerCardInput(
            person_name="阿哲",
            tier=Tier.CRYSTAL,
            source_cursor_seq=2,
            first_hand_records=f"[rec_{rec_id}] 每年1月15日过生日",
        ),
    )
    assert dream_prof == "lora:mw-cupid-dpo-lora"
    assert len(organ1_calls) == 1
    assert len(organ2_calls) == 3


@pytest.mark.asyncio
async def test_format_extract_calendar_context_and_gateway_prompt_injection() -> None:
    expected_2027_03_01 = (
        "2027-03-01 ("
        "今天=周一；"
        "昨天=2027-02-28，明天=2027-03-02，后天=2027-03-03；"
        "本周:周一=2027-03-01,周二=2027-03-02,周三=2027-03-03,周四=2027-03-04,"
        "周五=2027-03-05,周六=2027-03-06,周日=2027-03-07；"
        "下周:下周一=2027-03-08,下周二=2027-03-09,下周三=2027-03-10,下周四=2027-03-11,"
        "下周五=2027-03-12,下周六=2027-03-13,下周日=2027-03-14"
        ")"
    )
    assert format_extract_calendar_context("2027-03-01") == expected_2027_03_01

    # Idempotent when already enriched, and pass-through on non-ISO strings
    assert format_extract_calendar_context(expected_2027_03_01) == expected_2027_03_01
    assert format_extract_calendar_context("not-a-date") == "not-a-date"
    assert format_extract_calendar_context("2027-02-30") == "2027-02-30"

    # Mid-week Friday across year boundary (2027-01-01 is Friday -> Monday is 2026-12-28, next Saturday is 2027-01-09)
    jan1_ctx = format_extract_calendar_context("2027-01-01")
    assert "今天=周五；" in jan1_ctx
    assert "周一=2026-12-28" in jan1_ctx
    assert "下周六=2027-01-09" in jan1_ctx

    # ModelGateway.extract_record injects enriched calendar context into <current_date>
    # while keeping clean ISO current_date in structured_context["payload"]["current_date"]
    fake = FakeAdapter()
    gw = ModelGateway(
        Settings(_env_file=None, environment="test", ai_primary_provider="fake"),
        adapters={"fake": fake},
    )
    await gw.extract_record(
        scope=UserScope(new_id()),
        payload=ExtractRecordInput(
            text="跟阿哲约了下周三，哦不对说错了应该是下周四去看展。",
            current_date="2027-03-01",
            input_source="voice",
            known_persons=[],
        ),
    )
    assert len(fake.recorded_requests) == 1
    outbound = fake.recorded_requests[0]
    assert f"<current_date>{expected_2027_03_01}</current_date>" in outbound.prompt
    assert outbound.structured_context["payload"]["current_date"] == "2027-03-01"
