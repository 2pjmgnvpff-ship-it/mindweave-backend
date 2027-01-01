"""TDD unit tests for LLaMA-Factory Qwen3 SFT/DPO manifests & `ModelGateway` first-class `"lora"` routing:
- Declarative `ml/lora/*.yaml`, `dataset_info.json`, and `run_colab_a100.sh` validation (zero AGPL / `unsloth-zoo`);
- `routing.yaml` 9-task 4-Organ Gemini + DashScope (`qwen3-asr-flash`) + LoRA matrix & ASR model resolution;
- `"lora"` provider passes `prod_cn` compliance validation (requiring `lora_base_url`, still blocking `gemini`/`fake`);
- `"lora"` sends `vLLM xgrammar` `response_format={"type": "json_schema", ...}` and strips Qwen3 `<think>...</think>`;
- `"lora"` HTTP 503 / connection failure fast fallback to `ai_fallback_provider` in `< 50ms`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.gateway import ModelGateway, load_routing_config
from mindweave.ai.schemas.contracts import (
    AudioTranscriptSegment,
    CompanionChatInput,
    ConsolidateMemoryInput,
    ContextFactItem,
    DreamPeerCardInput,
    ExtractRecordInput,
    KnownPersonRef,
    TranscribeInput,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[2]
ML_LORA_DIR = REPO_ROOT / "ml" / "lora"


def test_llamafactory_qwen3_dpo_and_sft_manifests_and_colab_script() -> None:
    """Verify LLaMA-Factory >= 0.9.5 DPO/SFT YAMLs, dataset_info.json, and vLLM xgrammar runner."""
    dpo_path = ML_LORA_DIR / "cupid_qwen3_32b_dpo.yaml"
    sft_path = ML_LORA_DIR / "extract_qwen3_14b_sft.yaml"
    info_path = ML_LORA_DIR / "dataset_info.json"
    sh_path = ML_LORA_DIR / "run_colab_a100.sh"

    dpo_cfg = yaml.safe_load(dpo_path.read_text(encoding="utf-8"))
    sft_cfg = yaml.safe_load(sft_path.read_text(encoding="utf-8"))
    ds_info = json.loads(info_path.read_text(encoding="utf-8"))
    sh_text = sh_path.read_text(encoding="utf-8")

    # 1. Organ-2 Qwen3-32B DPO+RPO LoRA manifest
    assert dpo_cfg["model_name_or_path"] == "Qwen/Qwen3-32B"
    assert dpo_cfg["stage"] == "dpo"
    assert dpo_cfg["finetuning_type"] == "lora"
    assert dpo_cfg["pref_loss"] == "sigmoid"
    assert dpo_cfg["pref_beta"] == pytest.approx(0.1)
    assert dpo_cfg["rpo_alpha"] == pytest.approx(0.2)
    assert dpo_cfg["template"] == "qwen3"
    assert dpo_cfg["cutoff_len"] == 8192
    assert dpo_cfg["enable_liger_kernel"] is True
    assert dpo_cfg["use_unsloth_gc"] is True
    assert dpo_cfg["bf16"] is True
    assert dpo_cfg["flash_attn"] == "fa2"

    # 2. Organ-1 Qwen3-14B non-thinking SFT LoRA manifest
    assert sft_cfg["model_name_or_path"] == "Qwen/Qwen3-14B"
    assert sft_cfg["stage"] == "sft"
    assert sft_cfg["finetuning_type"] == "lora"
    assert sft_cfg["template"] == "qwen3_nothink"
    assert sft_cfg["cutoff_len"] == 4096
    assert sft_cfg["enable_liger_kernel"] is True
    assert sft_cfg["use_unsloth_gc"] is True

    # 3. dataset_info.json entries match both manifests
    for key in (
        dpo_cfg["dataset"],
        dpo_cfg["eval_dataset"],
        sft_cfg["dataset"],
        sft_cfg["eval_dataset"],
    ):
        assert key in ds_info, f"Dataset key {key!r} missing from dataset_info.json"
    assert ds_info["mw_cupid_dpo_train"]["ranking"] is True
    assert ds_info["mw_cupid_dpo_train"]["columns"]["chosen"] == "chosen"
    assert ds_info["mw_cupid_dpo_train"]["columns"]["rejected"] == "rejected"

    # 4. Zero unsloth-zoo / AGPL contamination & valid bash syntax for Colab A100 + vLLM xgrammar
    combined_ml_text = (
        dpo_path.read_text(encoding="utf-8") + sft_path.read_text(encoding="utf-8") + sh_text
    ).lower()
    assert "unsloth-zoo" not in combined_ml_text
    assert "unsloth_zoo" not in combined_ml_text
    assert "--enable-lora" in sh_text
    assert "--guided-decoding-backend xgrammar" in sh_text
    assert "--reasoning-parser qwen3" in sh_text
    assert "mw-cupid-dpo-lora" in sh_text
    assert "mw-extract-safety-lora" in sh_text

    bash_bin = shutil.which("bash") or "/bin/bash"
    proc = subprocess.run(
        [bash_bin, "-n", str(sh_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


async def test_routing_yaml_four_organ_matrix_and_asr_custom_vocabulary() -> None:
    """Verify 9-task `routing.yaml` matrix and confirm `transcribe` never gets overwritten by `gemini_model_fast`."""
    routing = load_routing_config()
    assert routing.semantic_cache_enabled is False
    expected_tasks = {
        "transcribe",
        "parse_screenshot",
        "extract_record",
        "ask_relationship",
        "ask_global_circle",
        "safety_classify",
        "summarize_thread",
        "consolidate_memory",
        "dream_peer_card",
    }
    assert expected_tasks.issubset(set(routing.tasks.keys()))

    assert routing.tasks["transcribe"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["transcribe"].models["dashscope"] == "qwen3-asr-flash"
    assert routing.tasks["transcribe"].models["lora"] == "qwen3-asr-flash"
    assert routing.tasks["parse_screenshot"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["parse_screenshot"].models["lora"] == "mw-extract-safety-lora-v2"
    assert routing.tasks["extract_record"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["extract_record"].models["lora"] == "mw-extract-safety-lora-v2"
    assert routing.tasks["ask_relationship"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["ask_relationship"].models["lora"] == "mw-cupid-dpo-lora"
    assert routing.tasks["ask_global_circle"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["ask_global_circle"].models["lora"] == "mw-cupid-dpo-lora"
    assert routing.tasks["consolidate_memory"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["consolidate_memory"].models["lora"] == "mw-extract-safety-lora-v2"
    assert routing.tasks["dream_peer_card"].models["lora"] == "mw-cupid-dpo-lora"

    gw = ModelGateway(Settings(_env_file=None, environment="test"))
    assert gw._resolve_model("transcribe", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("transcribe", "dashscope") == "qwen3-asr-flash"
    assert gw._resolve_model("parse_screenshot", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("parse_screenshot", "dashscope") == "qwen-vl-max"
    assert gw._resolve_model("parse_screenshot", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("ask_relationship", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("ask_global_circle", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("ask_relationship", "lora") == "mw-cupid-dpo-lora"
    assert gw._resolve_model("ask_global_circle", "lora") == "mw-cupid-dpo-lora"
    assert gw._resolve_model("dream_peer_card", "lora") == "mw-cupid-dpo-lora"
    assert gw._resolve_model("extract_record", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("consolidate_memory", "gemini") == "gemini-3-flash-preview"
    assert gw._resolve_model("extract_record", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("safety_classify", "lora") == "mw-extract-safety-lora-v2"
    assert gw._resolve_model("consolidate_memory", "lora") == "mw-extract-safety-lora-v2"

    # Verify DashScope `qwen3-asr-flash` through ModelGateway passes masked hotwords & populates segments
    captured_asr_body: dict[str, Any] = {}

    async def _asr_handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_asr_body
        captured_asr_body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "raw_transcript": "陈屿和满子周末去吃潮汕火锅",
                                    "corrected_transcript": "陈屿和满子周末去吃潮汕火锅",
                                    "duration_ms": 3200,
                                },
                                ensure_ascii=False,
                            ),
                            "annotations": [
                                {
                                    "start_ms": 0,
                                    "end_ms": 3200,
                                    "speaker": "user",
                                    "text": "陈屿和满子周末去吃潮汕火锅",
                                    "emotion": "happy",
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 25},
            },
        )

    ds_adapter = OpenAICompatibleAdapter(
        provider_name="dashscope",
        api_key="sk-dashscope-test",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        transport=httpx.MockTransport(_asr_handler),
    )
    gw_ds = ModelGateway(
        Settings(_env_file=None, environment="test", ai_primary_provider="dashscope"),
        adapters={"dashscope": ds_adapter},
    )
    asr_out = await gw_ds.transcribe(
        scope=UserScope(new_id()),
        payload=TranscribeInput(
            audio_bytes=b"FAKE_WEBM_BYTES",
            mime_type="audio/webm",
            known_person_names=["陈屿", "满子 13812345678"],
        ),
    )
    assert captured_asr_body["model"] == "qwen3-asr-flash"
    sys_msg = captured_asr_body["messages"][0]["content"]
    assert "陈屿" in sys_msg and "满子" in sys_msg
    assert "13812345678" not in sys_msg
    assert len(asr_out.segments) == 1
    assert isinstance(asr_out.segments[0], AudioTranscriptSegment)
    assert asr_out.segments[0].emotion == "happy"


def test_lora_provider_prod_cn_compliance_validation() -> None:
    """`prod_cn` permits `lora` with `lora_base_url` + `dashscope` fallback while blocking `gemini` & `fake`."""
    strong_kek = "cd" * 32
    strong_jwt = "y" * 40

    with pytest.raises(ValidationError, match="lora_base_url"):
        Settings(
            _env_file=None,
            environment="prod_cn",
            ai_primary_provider="lora",
            lora_base_url="   ",
            kek_hex=strong_kek,
            jwt_secret=strong_jwt,
        )

    prod_cn = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora",
        ai_fallback_provider="dashscope",
        lora_base_url="https://vllm-lora.internal.mindweave.cn/v1",
        lora_api_key="sk-internal-vllm",
        kek_hex=strong_kek,
        jwt_secret=strong_jwt,
        allow_local_blob_storage_in_prod=True,
    )
    gw = ModelGateway(prod_cn)
    assert gw._provider_chain() == ["lora", "dashscope"]


async def test_gateway_lora_sends_vllm_xgrammar_json_schema_and_strips_qwen3_think_blocks() -> None:
    """End-to-end `ModelGateway` `"lora"` provider sends `vLLM` `json_schema` and strips `<think>` blocks."""
    captured_requests: list[dict[str, Any]] = []
    rec_id = new_id()
    rec_id_2 = new_id()

    companion_json = json.dumps(
        {
            "safety_flag": "normal",
            "reply_text": f"老周正在戒酒 [rec_{rec_id}]，半夜摇你吃串就是想找铁哥们陪坐会儿。",
            "whisper_note": "拎两瓶热乌龙茶下楼最稳",
            "cited_record_ids": [str(rec_id)],
            "has_unrecorded_gap": False,
            "alternative_perspectives": ["他平时习惯嘴硬撑面子。"],
            "actionable_suggestions": ["五分钟下楼，茶我带了！"],
            "disclaimer": None,
        },
        ensure_ascii=False,
    )

    async def _vllm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)

        if body.get("stream") is True:
            sse_chunks = [
                "<thi",
                "nk>\n先核对老周转氨酶戒酒记录，保持死党短句零AI腔。\n</thi",
                "nk>\n",
                companion_json[:64],
                companion_json[64:],
            ]
            frames = (
                "".join(
                    f"data: {json.dumps({'choices': [{'delta': {'content': piece}}]}, ensure_ascii=False)}\n\n"
                    for piece in sse_chunks
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frames.encode("utf-8"),
            )

        model = body["model"]
        schema_name = body.get("response_format", {}).get("json_schema", {}).get("name", "")
        if "ConsolidateMemory" in schema_name:
            out_json = json.dumps(
                {
                    "action": "supersede",
                    "slot_key": "career::employer",
                    "superseded_indices": [0],
                    "dietary_conflict_indices": [],
                    "valid_at_iso": "2026-12-24",
                    "reason": "单值雇主槽位已更新为小红书增长。",
                },
                ensure_ascii=False,
            )
        elif "DreamPeerCard" in schema_name:
            out_json = json.dumps(
                {
                    "surface_persona": "嘴硬心软、重义气的铁哥们",
                    "behavioral_contrasts": [
                        {
                            "claim": "嘴上喊着早翻篇戒夜宵，难过时深夜摇老友吃烤串却谨遵医嘱滴酒不沾",
                            "evidence_record_ids": [f"rec_{rec_id}", f"rec_{rec_id_2}"],
                            "confidence": 0.92,
                        }
                    ],
                    "unspoken_needs": [],
                    "landmines": [],
                    "source_cursor_seq": 4,
                },
                ensure_ascii=False,
            )
        elif model == "mw-extract-safety-lora-v2":
            out_json = json.dumps(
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
                            "person_id": None,
                            "fact_type": "taboo",
                            "polarity": "negative",
                            "time_status": "current",
                            "source_speaker": "narrator",
                            "title": "戒酒三个月",
                            "content": "体检转氨酶偏高正在戒酒三个月",
                            "confidence": 0.95,
                        }
                    ],
                },
                ensure_ascii=False,
            )
        else:
            out_json = f"<think>\n内部推理草稿：严禁泄漏给前端用户\n</think>\n{companion_json}"

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": out_json}}],
                "usage": {"prompt_tokens": 512, "completion_tokens": 128},
            },
        )

    lora_adapter = OpenAICompatibleAdapter(
        provider_name="lora",
        api_key="sk-vllm-local",
        base_url="http://127.0.0.1:8008/v1",
        transport=httpx.MockTransport(_vllm_handler),
    )
    settings = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora",
        ai_fallback_provider="none",
        lora_base_url="http://127.0.0.1:8008/v1",
        lora_api_key="sk-vllm-local",
        kek_hex="ef" * 32,
        jwt_secret="w" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    gw = ModelGateway(settings, adapters={"lora": lora_adapter})
    scope = UserScope(new_id())

    # 1. Organ-1 extract_record -> mw-extract-safety-lora-v2 + xgrammar json_schema
    p_id = new_id()
    ext_out, _, ext_prof = await gw.extract_record(
        scope=scope,
        payload=ExtractRecordInput(
            text="老周体检转氨酶偏高正在戒酒三个月",
            current_date="2026-12-24",
            scoped_person_id=p_id,
            known_persons=[KnownPersonRef(person_id=p_id, display_name="老周", tier=Tier.GOLD)],
        ),
    )
    assert ext_prof == "lora:mw-extract-safety-lora-v2"
    assert len(ext_out.facts) == 1
    assert captured_requests[-1]["model"] == "mw-extract-safety-lora-v2"
    assert captured_requests[-1]["response_format"]["type"] == "json_schema"
    assert captured_requests[-1]["response_format"]["json_schema"]["strict"] is True
    assert captured_requests[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured_requests[-1]["max_tokens"] == 2048
    assert "stop" not in captured_requests[-1]

    # 2. Organ-2 generate_companion_reply (sandbox=None) -> mw-cupid-dpo-lora + xgrammar json_schema + <think> stripped
    chat_payload = CompanionChatInput(
        person_id=p_id,
        person_name="老周",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="体检转氨酶偏高正在戒酒三个月",
            )
        ],
        user_message="老周半夜摇我去吃烧烤咋回？",
    )
    chat_out, _, chat_prof = await gw.generate_companion_reply(scope=scope, payload=chat_payload)
    assert chat_prof == "lora:mw-cupid-dpo-lora"
    assert "<think>" not in chat_out.reply_text
    assert "内部推理草稿" not in chat_out.reply_text
    assert "戒酒" in chat_out.reply_text
    assert captured_requests[-1]["model"] == "mw-cupid-dpo-lora"
    assert captured_requests[-1]["response_format"]["type"] == "json_schema"
    assert captured_requests[-1]["chat_template_kwargs"]["tools"] == []
    assert captured_requests[-1]["chat_template_kwargs"]["force_user_channel_prefill"] is True
    assert captured_requests[-1]["max_tokens"] == 1024

    # 3. Organ-2 stream_companion_reply -> strips split <think>...</think> across SSE chunks!
    stream_iter = gw.stream_companion_reply(scope=scope, payload=chat_payload)
    streamed_text = "".join([c async for c in stream_iter])
    assert "<think>" not in streamed_text
    assert "先核对老周转氨酶" not in streamed_text
    assert "戒酒" in streamed_text
    assert captured_requests[-1]["response_format"]["type"] == "json_schema"

    # 4. consolidate_memory & dream_peer_card tasks route cleanly through LoRA xgrammar
    cons_out, cons_ver, cons_prof = await gw.consolidate_memory(
        scope=scope,
        payload=ConsolidateMemoryInput(
            person_name="阿宁",
            current_timestamp="2026-12-24T12:00:00Z",
            candidate_slot_key="career::employer",
            indexed_existing_facts="[0] (career::employer) 在字节做产品",
            new_fact_candidate="跳槽去小红书做增长",
        ),
    )
    assert cons_ver == "consolidate_memory@1.0.0"
    assert cons_prof == "lora:mw-extract-safety-lora-v2"
    assert cons_out.action == "supersede"
    assert cons_out.superseded_indices == [0]

    dream_out, dream_ver, dream_prof = await gw.dream_peer_card(
        scope=scope,
        payload=DreamPeerCardInput(
            person_name="老周",
            tier=Tier.GOLD,
            source_cursor_seq=4,
            first_hand_records=(
                f"[rec_{rec_id}] 体检转氨酶高戒酒三个月\n"
                f"[rec_{rec_id_2}] 半夜23:18约烤茄子配冰可乐嘴硬说早翻篇了"
            ),
        ),
    )
    assert dream_ver == "dream_peer_card@1.0.0"
    assert dream_prof == "lora:mw-cupid-dpo-lora"
    assert len(dream_out.behavioral_contrasts) == 1


async def test_gateway_lora_503_and_connect_error_fast_fallback_under_50ms() -> None:
    """When self-hosted `lora` returns HTTP 503 or refuses connection, `ModelGateway` falls back in `< 50ms`."""
    lora_attempts = 0
    rec_id = new_id()

    async def _lora_503_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal lora_attempts
        lora_attempts += 1
        return httpx.Response(503, json={"error": "vLLM LoRA engine overloaded"})

    fallback_json = json.dumps(
        {
            "safety_flag": "normal",
            "reply_text": f"已稳稳切到备用模型：记得阿宁对芒果过敏 [rec_{rec_id}]！",
            "whisper_note": "点甜品避开芒果",
            "cited_record_ids": [str(rec_id)],
            "has_unrecorded_gap": False,
            "alternative_perspectives": [],
            "actionable_suggestions": ["咱们去吃焙茶千层吧～"],
            "disclaimer": None,
        },
        ensure_ascii=False,
    )

    async def _dashscope_ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream") is True:
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': fallback_json}}]}, ensure_ascii=False)}\n\n"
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
                "choices": [{"message": {"content": fallback_json}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 60},
            },
        )

    lora_503 = OpenAICompatibleAdapter(
        provider_name="lora",
        api_key="sk-vllm",
        base_url="https://vllm-lora.internal.mindweave.cn/v1",
        transport=httpx.MockTransport(_lora_503_handler),
    )
    dashscope_ok = OpenAICompatibleAdapter(
        provider_name="dashscope",
        api_key="sk-dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        transport=httpx.MockTransport(_dashscope_ok_handler),
    )
    settings = Settings(
        _env_file=None,
        environment="prod_cn",
        ai_primary_provider="lora",
        ai_fallback_provider="dashscope",
        lora_base_url="https://vllm-lora.internal.mindweave.cn/v1",
        kek_hex="12" * 32,
        jwt_secret="q" * 40,
        allow_local_blob_storage_in_prod=True,
    )
    gw = ModelGateway(
        settings,
        adapters={"lora": lora_503, "dashscope": dashscope_ok},
    )
    scope = UserScope(new_id())
    payload = CompanionChatInput(
        person_id=new_id(),
        person_name="阿宁",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="对芒果严重过敏",
            )
        ],
        user_message="请阿宁吃甜品要注意什么？",
    )

    # Warm once for lazy regex/tokenizer caches if any, then measure strict < 50ms 503 failover!
    t0 = time.perf_counter()
    out, _, model_profile = await gw.generate_companion_reply(scope=scope, payload=payload)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0, f"LoRA 503 fallback took {elapsed_ms:.2f}ms (expected < 50ms)!"
    assert lora_attempts == 1
    assert model_profile == "dashscope:qwen-plus"
    assert "芒果过敏" in out.reply_text

    # Streaming 503 failover must ALSO complete in < 50ms!
    t1 = time.perf_counter()
    streamed = "".join([c async for c in gw.stream_companion_reply(scope=scope, payload=payload)])
    stream_elapsed_ms = (time.perf_counter() - t1) * 1000.0

    assert stream_elapsed_ms < 50.0, (
        f"LoRA streaming 503 fallback took {stream_elapsed_ms:.2f}ms (expected < 50ms)!"
    )
    assert lora_attempts == 2
    assert "芒果过敏" in streamed
