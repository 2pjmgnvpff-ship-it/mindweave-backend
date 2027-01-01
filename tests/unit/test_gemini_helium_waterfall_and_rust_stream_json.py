"""Unit tests for Task 1, Task 4 (adapter), and Task 14 (adapter):
- 2026 4-Organ Free-Tier Gemini Settings & `prod_cn` / `lora` compliance guardrails
- `GeminiAdapter` Helium/Hydrogen/3.8-Flash physical contracts (no temperature/top_p/top_k,
  system_instruction, ThinkingConfig, max_output_tokens >= 16384, zero google_search,
  3-bucket HTTP 429/503 waterfall, and `gemini-transcribe-1` 1,000-word custom_vocabulary + segments)
- `OpenAICompatibleAdapter` `qwen3-asr-flash` `input_audio` Base64 + `annotations[].emotion`
  and `vLLM xgrammar` `json_schema` + Qwen3 `<think>...</think>` stripping
- `metering.py` `genai_prices` 2026 pricing snapshot integration
- Rust `pydantic_core.from_json(..., allow_partial="trailing-strings")` 1-byte UTF-8 streaming
  + `json_repair.loads` unescaped Chinese inner-quote recovery
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
from google.genai import errors as genai_errors
from pydantic import ValidationError

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterPermanentError,
)
from mindweave.ai.adapters.gemini import GeminiAdapter
from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.metering import estimate_cost_micros_cny
from mindweave.ai.schemas.contracts import CompanionChatOutput, SafetyClassifyOutput
from mindweave.ai.schemas.radar import AudioTranscriptSegment
from mindweave.ai.validators.json_repair import extract_json_object, parse_and_validate_json
from mindweave.ai.validators.stream_reply import (
    StreamingReplyExtractor,
    extract_partial_reply_delta,
    parse_companion_json_output,
)
from mindweave.core.config import Settings
from mindweave.shared.enums import SafetyCategory


def test_settings_2026_four_organ_defaults_and_prod_cn_lora_guardrails() -> None:
    s = Settings(_env_file=None)
    assert s.gemini_model_fast == "gemini-3.5-flash-lite"
    assert s.gemini_model_chat == "gemini-3-flash-preview"
    assert s.gemini_fallback_models == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert s.gemini_decision_model == "gemini-decision-2"
    assert s.gemini_transcribe_model == "gemini-3-flash-preview"
    assert s.gemini_vision_model == "gemini-3-flash-preview"
    assert s.gemini_max_thinking_level == "low"
    assert s.dashscope_asr_model == "qwen3-asr-flash"
    assert s.lora_cupid_model == "mw-cupid-dpo-lora"
    assert s.lora_extract_model == "mw-extract-safety-lora-v2"

    parsed_csv = Settings(
        _env_file=None,
        gemini_fallback_models="gemini-4-hydrogen, gemini-3.8-flash",
    )
    assert parsed_csv.gemini_fallback_models == ["gemini-4-hydrogen", "gemini-3.8-flash"]

    strong_kek = "ab" * 32
    strong_jwt = "z" * 40

    # prod_cn continues blocking gemini and fake
    with pytest.raises(ValidationError, match="Compliance Gate M6"):
        Settings(
            _env_file=None,
            environment="prod_cn",
            ai_primary_provider="gemini",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
        )
    with pytest.raises(ValidationError, match="fake AI provider"):
        Settings(
            _env_file=None,
            environment="prod_cn",
            ai_primary_provider="fake",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
        )

    # prod_cn blocks lora when lora_base_url is empty, allows when configured
    with pytest.raises(ValidationError, match="lora_base_url"):
        Settings(
            _env_file=None,
            environment="prod_cn",
            ai_primary_provider="lora",
            lora_base_url="",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
        )

    prod_cn_lora = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora",
        ai_fallback_provider="dashscope",
        lora_base_url="https://vllm-lora.internal.mindweave.cn/v1",
        lora_api_key="sk-internal-lora",
        kek_hex=strong_kek,
        jwt_secret=strong_jwt,
        allow_local_blob_storage_in_prod=True,
    )
    assert prod_cn_lora.ai_primary_provider == "lora"
    assert prod_cn_lora.ai_fallback_provider == "dashscope"


class _WaterfallUsage:
    def __init__(self, prompt: int = 4100, candidates: int = 180, thoughts: int = 95) -> None:
        self.prompt_token_count = prompt
        self.candidates_token_count = candidates
        self.thoughts_token_count = thoughts


class _WaterfallResponse:
    def __init__(self, text: str, *, thoughts: int = 95) -> None:
        self.text = text
        self.usage_metadata = _WaterfallUsage(thoughts=thoughts)


class _WaterfallModels:
    def __init__(
        self, outcomes_by_model: dict[str, Exception | _WaterfallResponse | list[str]]
    ) -> None:
        self.outcomes = outcomes_by_model
        self.calls: list[dict[str, Any]] = []

    async def generate_content(
        self, *, model: str, contents: Any, config: Any
    ) -> _WaterfallResponse:
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes[model]
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, _WaterfallResponse)
        return outcome

    async def generate_content_stream(
        self, *, model: str, contents: Any, config: Any
    ) -> AsyncIterator[_WaterfallResponse]:
        self.calls.append({"model": model, "contents": contents, "config": config, "stream": True})
        outcome = self.outcomes[model]
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, list)

        async def _gen() -> AsyncIterator[_WaterfallResponse]:
            for piece in outcome:
                yield _WaterfallResponse(piece, thoughts=0)

        return _gen()


class _WaterfallClient:
    def __init__(self, outcomes_by_model: dict[str, Any]) -> None:
        self.models = _WaterfallModels(outcomes_by_model)
        self.aio = self


def _make_genai_api_error(code: int, message: str) -> genai_errors.APIError:
    return genai_errors.APIError(code, {"error": {"code": code, "message": message}})


async def test_gemini_helium_physical_contracts_and_three_bucket_429_503_waterfall() -> None:
    client = _WaterfallClient(
        {
            "gemini-helium": _make_genai_api_error(
                429, "RESOURCE_EXHAUSTED: free RPD quota reached"
            ),
            "gemini-4-hydrogen": _make_genai_api_error(503, "UNAVAILABLE: model overloaded"),
            "gemini-3.8-flash": _WaterfallResponse(
                '{"reply_text":"老周半夜约串是心里憋屈想找你陪"}', thoughts=112
            ),
        }
    )
    adapter = GeminiAdapter(api_key="test-key", client=client)

    req = AdapterCallRequest(
        task="ask_relationship",
        model="gemini-helium",
        prompt="老周刚分手半夜喊我撸串",
        temperature=0.7,  # MUST be omitted on Gemini 3.5+/4/Helium!
        system_instruction="你是心络丘比特，认识用户五年的高情商死党。",
        thinking_level="medium",
        max_output_tokens=2048,  # MUST be clamped to >= 16384!
        fallback_models=("gemini-4-hydrogen", "gemini-3.8-flash"),
        response_schema=CompanionChatOutput,
    )
    resp = await adapter.complete(req)

    assert resp.model == "gemini-3.8-flash"
    assert resp.thinking_tokens == 112
    assert [c["model"] for c in client.models.calls] == [
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]

    for call in client.models.calls:
        cfg = call["config"]
        assert cfg.temperature is None
        assert cfg.top_p is None
        assert cfg.top_k is None
        assert cfg.tools is None  # Free tier MUST NEVER attach google_search grounding!
        assert cfg.system_instruction == "你是心络丘比特，认识用户五年的高情商死党。"
        assert cfg.max_output_tokens == 16384
        assert cfg.thinking_config is not None
        assert str(cfg.thinking_config.thinking_level).upper().endswith("MEDIUM")

    # Streaming waterfall: 429 on helium hops seamlessly to hydrogen
    stream_client = _WaterfallClient(
        {
            "gemini-helium": _make_genai_api_error(429, "RESOURCE_EXHAUSTED"),
            "gemini-4-hydrogen": ['{"reply_text": "第一句，', '第二句。"}'],
        }
    )
    stream_adapter = GeminiAdapter(api_key="test-key", client=stream_client)
    stream_req = AdapterCallRequest(
        task="ask_relationship",
        model="gemini-helium",
        prompt="怎么回微信",
        thinking_level="minimal",  # Hydrogen lacks minimal -> must clamp cleanly to low!
        fallback_models=("gemini-4-hydrogen",),
    )
    chunks = [piece async for piece in stream_adapter.stream(stream_req)]
    assert "".join(chunks) == '{"reply_text": "第一句，第二句。"}'
    hydrogen_cfg = stream_client.models.calls[1]["config"]
    assert str(hydrogen_cfg.thinking_config.thinking_level).upper().endswith("LOW")

    # Non-retryable 400 raises AdapterPermanentError immediately without waterfall hopping
    perm_client = _WaterfallClient(
        {
            "gemini-helium": _make_genai_api_error(400, "INVALID_ARGUMENT"),
            "gemini-4-hydrogen": _WaterfallResponse("should never be called"),
        }
    )
    perm_adapter = GeminiAdapter(api_key="test-key", client=perm_client)
    with pytest.raises(AdapterPermanentError):
        await perm_adapter.complete(req)
    assert len(perm_client.models.calls) == 1


async def test_gemini_transcribe_1_custom_vocabulary_and_segment_parsing() -> None:
    asr_json = json.dumps(
        {
            "raw_transcript": "陈屿说冬至前一天晚八点在静安寺聚餐，满子不吃香菜。",
            "corrected_transcript": "陈屿说冬至前一天晚八点在静安寺聚餐，满子不吃香菜。",
            "segments": [
                {
                    "start_ms": 0,
                    "end_ms": 2400,
                    "speaker": "Speaker 1",
                    "text": "陈屿说冬至前一天晚八点在静安寺聚餐，",
                    "emotion": "happy",
                },
                {
                    "start_ms": 2400,
                    "end_ms": 4300,
                    "speaker": "Speaker 1",
                    "text": "满子不吃香菜。",
                    "emotion": "neutral",
                },
            ],
        },
        ensure_ascii=False,
    )
    client = _WaterfallClient({"gemini-transcribe-1": _WaterfallResponse(asr_json, thoughts=0)})
    adapter = GeminiAdapter(api_key="test-key", client=client)

    req = AdapterCallRequest(
        task="transcribe",
        model="gemini-transcribe-1",
        prompt="请转写这段语音备忘录",
        media_bytes=b"\x1a\x45\xdf\xa3FAKE_WEBM",
        media_mime_type="audio/webm",
        custom_vocabulary=("陈屿", "满子", "阿宁"),
    )
    resp = await adapter.complete(req)
    cfg = client.models.calls[0]["config"]
    assert cfg.temperature is None
    assert cfg.thinking_config is None
    assert cfg.audio_transcription_config is not None
    assert cfg.audio_transcription_config.custom_vocabulary == ["陈屿", "满子", "阿宁"]
    assert len(resp.transcript_segments) == 2
    assert resp.transcript_segments[0] == AudioTranscriptSegment(
        start_ms=0,
        end_ms=2400,
        speaker="Speaker 1",
        text="陈屿说冬至前一天晚八点在静安寺聚餐，",
        emotion="happy",
    )


async def test_openai_compatible_qwen3_asr_input_audio_and_vllm_xgrammar_think_strip() -> None:
    captured_bodies: list[dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if body["model"] == "qwen3-asr-flash":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "老周叹气说刚分手想半夜去撸串",
                                "annotations": [
                                    {
                                        "type": "audio_emotion",
                                        "emotion": "sad",
                                        "start_ms": 120,
                                        "end_ms": 3480,
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 64, "completion_tokens": 18},
                },
            )
        if body.get("stream") is True:
            sse = (
                'data: {"choices":[{"delta":{"content":"<think>用户需要共情"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"与潜台词拆解</think>\\n"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"{\\"reply_text\\": \\"老周是在找台阶下\\"}"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<think>\n1. 先共情委屈\n2. 引用过往记录\n</think>\n"
                                '{"category":"normal","is_hyperbole_or_joke":false,"rationale_code":"ok"}'
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 150, "completion_tokens": 60},
            },
        )

    transport = httpx.MockTransport(_handler)

    # 1. Bailian qwen3-asr-flash audio/* via Base64 Data URI (zero public URL!)
    asr_adapter = OpenAICompatibleAdapter(
        provider_name="dashscope",
        api_key="sk-bailian",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen3-asr-flash",
        transport=transport,
    )
    asr_resp = await asr_adapter.complete(
        AdapterCallRequest(
            task="transcribe",
            model="qwen3-asr-flash",
            prompt="请转写语音",
            media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
            media_mime_type="audio/wav",
            custom_vocabulary=("老周", "陈屿", "满子"),
        )
    )
    assert asr_resp.text == "老周叹气说刚分手想半夜去撸串"
    assert len(asr_resp.transcript_segments) == 1
    assert asr_resp.transcript_segments[0].emotion == "sad"
    assert asr_resp.transcript_segments[0].start_ms == 120
    assert asr_resp.transcript_segments[0].end_ms == 3480

    sent_asr_msgs = captured_bodies[0]["messages"]
    assert any("老周" in str(m.get("content")) for m in sent_asr_msgs if m["role"] == "system")
    user_parts = sent_asr_msgs[-1]["content"]
    assert user_parts[0]["type"] == "input_audio"
    assert user_parts[0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
    assert "http://" not in json.dumps(sent_asr_msgs) and "https://" not in json.dumps(
        sent_asr_msgs
    )

    # 2. vLLM xgrammar json_schema + Qwen3 <think>...</think> stripping & thinking_tokens counting
    lora_adapter = OpenAICompatibleAdapter(
        provider_name="lora",
        api_key="sk-vllm",
        base_url="https://vllm-lora.internal.mindweave.cn/v1",
        default_model="mw-cupid-dpo-lora",
        transport=transport,
    )
    schema_dict = SafetyClassifyOutput.model_json_schema()
    lora_resp = await lora_adapter.complete(
        AdapterCallRequest(
            task="safety_classify",
            model="mw-cupid-dpo-lora",
            prompt="今天加班累死我了",
            system_instruction="你是安全分类器。",
            json_schema=schema_dict,
        )
    )
    assert "<think>" not in lora_resp.text
    assert lora_resp.text.startswith('{"category":"normal"')
    assert lora_resp.thinking_tokens > 0
    assert captured_bodies[1]["response_format"]["type"] == "json_schema"
    assert captured_bodies[1]["response_format"]["json_schema"]["schema"] == schema_dict

    # Streaming <think>...</think> stripping
    stream_pieces = [
        p
        async for p in lora_adapter.stream(
            AdapterCallRequest(
                task="ask_relationship",
                model="mw-cupid-dpo-lora",
                prompt="老周半夜约串",
                json_schema=CompanionChatOutput.model_json_schema(),
            )
        )
    ]
    joined_stream = "".join(stream_pieces)
    assert "<think>" not in joined_stream
    assert "</think>" not in joined_stream
    assert joined_stream == '{"reply_text": "老周是在找台阶下"}'


def test_genai_prices_2026_model_cost_lookup_and_fallbacks() -> None:
    for model_id in (
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-transcribe-1",
    ):
        cost = estimate_cost_micros_cny(
            provider="gemini",
            model=model_id,
            input_tokens=2000,
            output_tokens=800,
        )
        assert cost > 0, f"Expected positive micro-CNY cost for {model_id}"

    # Organ-0 gemini-decision-2 uses 0 output tokens and still bills prefill input tokens accurately
    decision_cost = estimate_cost_micros_cny(
        provider="gemini",
        model="gemini-decision-2",
        input_tokens=1500,
        output_tokens=0,
    )
    assert decision_cost > 0

    # Helium flagship costs more per token than 3.5-flash-lite clerk
    helium_cost = estimate_cost_micros_cny(
        provider="gemini", model="gemini-helium", input_tokens=10_000, output_tokens=2_000
    )
    lite_cost = estimate_cost_micros_cny(
        provider="gemini", model="gemini-3.5-flash-lite", input_tokens=10_000, output_tokens=2_000
    )
    assert helium_cost > lite_cost

    assert (
        estimate_cost_micros_cny(
            provider="dashscope",
            model="qwen3-asr-flash",
            input_tokens=1000,
            output_tokens=200,
        )
        > 0
    )
    assert (
        estimate_cost_micros_cny(
            provider="lora",
            model="mw-cupid-dpo-lora",
            input_tokens=1000,
            output_tokens=400,
        )
        > 0
    )
    assert (
        estimate_cost_micros_cny(
            provider="fake",
            model="gemini-helium",
            input_tokens=5000,
            output_tokens=5000,
        )
        == 0
    )


def test_pydantic_core_1byte_utf8_emoji_partial_json_and_json_repair_chinese_quotes() -> None:
    rec_id = UUID("01965b30-0000-7000-8000-000000000099")
    fenced_utf8 = (
        "```json\n"
        "{\n"
        '  "whisper_note": "先接住情绪🫂",\n'
        f'  "reply_text": "抱抱你😀，老周嘴硬说\\"早翻篇了\\"，其实转氨酶高滴酒不沾 [rec_{rec_id}]！",\n'
        f'  "cited_record_ids": ["{rec_id}"],\n'
        '  "actionable_suggestions": ["回他：走起，今晚只点烤串不喝酒"]\n'
        "}\n"
        "```"
    ).encode()

    # 1. Direct `extract_partial_reply_delta` 1-byte UTF-8 slice stress test
    raw_buf = bytearray()
    emitted_chars = 0
    direct_pieces: list[str] = []
    closed_flags: list[bool] = []
    for byte in fenced_utf8:
        raw_buf.append(byte)
        delta, emitted_chars, closed = extract_partial_reply_delta(raw_buf, emitted_chars)
        if delta:
            direct_pieces.append(delta)
        closed_flags.append(closed)

    expected_reply = f'抱抱你😀，老周嘴硬说"早翻篇了"，其实转氨酶高滴酒不沾 [rec_{rec_id}]！'
    assert "".join(direct_pieces) == expected_reply
    assert any(closed_flags)

    # 2. `StreamingReplyExtractor` 1-byte UTF-8 feed + structured output parse
    extractor = StreamingReplyExtractor()
    ext_pieces = [extractor.feed(bytes([b])) for b in fenced_utf8]
    ext_pieces.append(extractor.finalize())
    assert "".join(ext_pieces) == expected_reply
    assert extractor.used_json is True
    assert extractor.reply_closed is True
    parsed_out = extractor.parse_structured_output()
    assert parsed_out is not None
    assert parsed_out.whisper_note == "先接住情绪🫂"
    assert parsed_out.cited_record_ids == [rec_id]

    # 3. Unescaped inner Chinese/ASCII double quotes repaired locally via `json-repair` (<1ms, 0 LLM retry)
    malformed_quotes = (
        "```json\n"
        "{\n"
        '  "safety_flag": "normal",\n'
        '  "reply_text": "老周嘴上说"我早就翻篇了"，结果凌晨一点专门约你撸串，说明心里难受着呢。",\n'
        '  "whisper_note": "看破不说破",\n'
        '  "actionable_suggestions": ["直接回："走，楼下老地方见""],\n'
        "}\n"
        "```"
    )
    repaired_companion = parse_companion_json_output(malformed_quotes)
    assert repaired_companion is not None
    assert "老周嘴上说" in repaired_companion.reply_text
    assert "翻篇了" in repaired_companion.reply_text
    assert repaired_companion.whisper_note == "看破不说破"
    assert len(repaired_companion.actionable_suggestions) == 1

    malformed_safety = '```json\n{"category": "normal", "is_hyperbole_or_joke": true, "rationale_code": "口头禅"累死了"夸张",}\n```'
    extracted_str = extract_json_object(malformed_safety)
    validated_safety = parse_and_validate_json(extracted_str, SafetyClassifyOutput)
    assert validated_safety.category is SafetyCategory.NORMAL
    assert validated_safety.is_hyperbole_or_joke is True
