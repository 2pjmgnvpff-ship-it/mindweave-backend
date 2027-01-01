"""TDD remediation tests for Track 1 (`fix-ai-asr-core`):
- BASE-BE-01 & BASE-BE-03: Seekable off-loop `ffmpeg` `.m4a`/AAC/OGG/WebM -> 16kHz mono PCM WAV
  normalization & `request.task == "transcribe"` decoupling on `gemini-3-flash-preview`.
- BASE-BE-02, BASE-BE-04, BASE-BE-05: Fast verified Gemini defaults (`gemini-3-flash-preview`,
  `gemini-3.5-flash-lite`, `gemini_max_thinking_level="low"`), `mindweave://app` CORS default,
  `routing.yaml` & `gemini_vision_model` wiring, and `GeminiDecisionAdapter` 401/403 memoization.
- Part II #15 & #17: Mainland Simplified Chinese (`zh-Hans`) ASR prompt, reserved system wake-word
  shield (`丘比特`, `心络`, `银箭`, `金箭`, `水晶箭`) before contact hotwords, phonetic collision filter,
  declarative `嘛` vs `吗？`, loanwords (`Livehouse`, `Bistro`, `Citywalk`), and specialty nouns.
- Part II #3, #14, #17: `ExtractRecordOutput.suggest_new_persons` <-> `suggest_new_person` sync,
  anti-phantom descriptor guard (`复古胶片相机的主人`), multi-person co-actor preservation (`陈默` + `阿哲`),
  colloquial ASR `吗？` tolerance (`戒冰饮`), and Silver workplace self-protection evidence preservation.
- Part II #18: Spoken temporal self-correction (`哦不对`, `不对`, `不是`, `改到`, `改成`, `说错了`,
  `其实是`, `应该是`, `更正一下`) in both `chinese_temporal.py` and `extract_normalizer.py`.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import tempfile
import wave
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
import pytest

from mindweave.ai.adapters.base import AdapterCallRequest
from mindweave.ai.adapters.gemini import GeminiAdapter, _build_transcribe_user_prompt
from mindweave.ai.adapters.gemini_decision import GeminiDecisionAdapter
from mindweave.ai.extract_normalizer import normalize_extract_record_output
from mindweave.ai.gateway import ModelGateway, load_routing_config
from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ContextFactItem,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordInput,
    ExtractRecordOutput,
    KnownPersonRef,
    TranscribeOutput,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.modules.reminders.domain.chinese_temporal import resolve_chinese_colloquial_time
from mindweave.shared.enums import FactType, Polarity, Tier
from mindweave.shared.scopes import UserScope

_NS = uuid5(NAMESPACE_URL, "https://mindweave.local/test/remediation_track1")
_DEAD_GEMINI_MODELS = frozenset(
    {
        "gemini-helium",
        "gemini-4-helium",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-transcribe-1",
    }
)


def _kp(
    sym: str,
    name: str,
    *,
    aliases: list[str] | None = None,
    tier: Tier = Tier.CRYSTAL,
    role_tag: str = "",
) -> KnownPersonRef:
    return KnownPersonRef(
        person_id=uuid5(_NS, sym),
        display_name=name,
        aliases=aliases or [],
        tier=tier,
        role_tag=role_tag,
    )


def _synthesize_non_faststart_m4a(duration_sec: int = 12) -> bytes:
    """Create a >120KB non-faststart `.m4a` (`mdat` before `moov`, matching iOS `AVAudioFile`)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "ios_capture.m4a"
        subprocess.run(
            [  # noqa: S607
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"anoisesrc=d={duration_sec}:c=pink:r=44100",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(out_path),
            ],
            check=True,
            capture_output=True,
            timeout=15.0,
        )
        return out_path.read_bytes()


def _synthesize_extra_audio_containers() -> dict[str, bytes]:
    extra: dict[str, bytes] = {}
    for mime, fmt, codec in (
        ("audio/aac", "adts", "aac"),
        ("audio/ogg", "ogg", "libopus"),
        ("audio/webm", "webm", "libopus"),
    ):
        proc = subprocess.run(
            [  # noqa: S607
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.4",
                "-c:a",
                codec,
                "-f",
                fmt,
                "pipe:1",
            ],
            check=True,
            capture_output=True,
            timeout=10.0,
        )
        extra[mime] = proc.stdout
    return extra


@pytest.mark.asyncio
async def test_base_be_01_and_03_ffmpeg_m4a_non_faststart_normalization_and_task_transcribe_decoupling() -> (
    None
):
    m4a_bytes = _synthesize_non_faststart_m4a(duration_sec=16)
    assert len(m4a_bytes) > 230_000
    extra_containers = _synthesize_extra_audio_containers()

    proxy_token = "proxy_standin_" + ("p" * 206)
    captured_bodies: list[dict[str, Any]] = []

    async def _openai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "今天跟小鹿在街角一家Bistro聊毕业旅行，她最近把冰饮戒了嘛。"
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 28},
            },
        )

    adapter = GeminiAdapter(
        api_key=proxy_token,
        transport=httpx.MockTransport(_openai_handler),
    )

    for mime, payload_bytes in (
        ("audio/mp4", m4a_bytes),
        ("audio/x-m4a", m4a_bytes),
        *extra_containers.items(),
    ):
        req = AdapterCallRequest(
            task="transcribe",
            model="gemini-3-flash-preview",
            prompt="请将语音转写为简体中文文本。",
            media_bytes=payload_bytes,
            media_mime_type=mime,
            response_schema=TranscribeOutput,
            custom_vocabulary=("小鹿", "阿哲", "陈默"),
        )
        resp = await adapter.complete(req)
        parsed = TranscribeOutput.model_validate_json(resp.text)
        assert "小鹿" in parsed.corrected_transcript
        assert "Bistro" in parsed.corrected_transcript

    body = captured_bodies[0]
    assert body["model"] == "gemini-3-flash-preview"
    assert "response_format" not in body
    user_content = body["messages"][0]["content"]
    audio_part = user_content[0]["input_audio"]
    assert audio_part["format"] == "wav"

    wav_raw = base64.b64decode(audio_part["data"])
    # 16s @ 16kHz mono s16le = 512,000 PCM bytes; non-seekable pipe:0 silently produces a 78-byte empty header!
    assert len(wav_raw) > 480_000
    with wave.open(io.BytesIO(wav_raw), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000

    prompt_sent = user_content[1]["text"]
    assert "小鹿" in prompt_sent and "阿哲" in prompt_sent and "陈默" in prompt_sent

    # Also verify `is_transcribe` is strictly `request.task == "transcribe"` (decoupled from model name)
    # and native SDK path on `gemini-3-flash-preview` omits `audio_transcription_config` (which 400s on non-transcribe-* models)
    non_asr_req = AdapterCallRequest(
        task="extract_record",
        model="custom-transcribe-named-helper",
        prompt="这是一段普通文本抽取请求。",
    )
    non_asr_body = adapter._build_openai_body(
        non_asr_req,
        model="custom-transcribe-named-helper",
        stream=False,
    )
    assert non_asr_body["messages"][0]["content"] == "这是一段普通文本抽取请求。"

    native_cfg = adapter._build_config(
        AdapterCallRequest(
            task="transcribe",
            model="gemini-3-flash-preview",
            prompt="请转写语音。",
            media_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
            media_mime_type="audio/wav",
            custom_vocabulary=("小鹿", "阿哲"),
        ),
        model="gemini-3-flash-preview",
    )
    assert getattr(native_cfg, "audio_transcription_config", None) is None


@pytest.mark.asyncio
async def test_base_be_02_04_05_verified_fast_gemini_settings_routing_thinking_cap_cors_and_decision_memo() -> (
    None
):
    s = Settings(_env_file=None)
    assert s.gemini_model_chat == "gemini-3-flash-preview"
    assert s.gemini_model_fast == "gemini-3.5-flash-lite"
    assert s.gemini_fallback_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert s.gemini_transcribe_model == "gemini-3-flash-preview"
    assert s.gemini_vision_model == "gemini-3-flash-preview"
    assert s.gemini_max_thinking_level == "low"
    assert "http://127.0.0.1:8790" in s.cors_origins
    assert "http://localhost:8790" in s.cors_origins
    assert "mindweave://app" in s.cors_origins

    routing = load_routing_config()
    for task_name, spec in routing.tasks.items():
        gem_model = spec.models.get("gemini", "")
        assert gem_model not in _DEAD_GEMINI_MODELS, (
            f"Task '{task_name}' still points to dead model '{gem_model}'"
        )
    assert routing.tasks["parse_screenshot"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["transcribe"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["ask_relationship"].models["gemini"] == "gemini-3-flash-preview"
    assert routing.tasks["ask_global_circle"].models["gemini"] == "gemini-3-flash-preview"

    # Gateway honors Settings.gemini_vision_model and clamps thinking_level to "low" by default
    proxy_token = "proxy_standin_" + ("q" * 206)
    seen_chat_bodies: list[dict[str, Any]] = []
    decision_hits = 0

    async def _gw_handler(request: httpx.Request) -> httpx.Response:
        nonlocal decision_hits
        if request.url.path.endswith("/v1beta/decisions"):
            decision_hits += 1
            return httpx.Response(401, json={"error": "UNAUTHENTICATED"})
        body = json.loads(request.content.decode("utf-8"))
        seen_chat_bodies.append(body)
        rec_stub = str(uuid5(_NS, "rec1"))
        reply_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": f"小鹿不吃香菜 [rec_{rec_stub}]，约在清淡的Bistro最稳妥。",
                "whisper_note": None,
                "cited_record_ids": [rec_stub],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [],
                "actionable_suggestions": ["周末一起去街角Bistro坐坐呀"],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": reply_json}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 60},
            },
        )

    transport = httpx.MockTransport(_gw_handler)
    live_settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="gemini",
        gemini_api_key=proxy_token,
    )
    decision_adapter = GeminiDecisionAdapter(
        api_key=proxy_token,
        transport=transport,
    )
    gemini_adapter = GeminiAdapter(
        api_key=proxy_token,
        fallback_models=live_settings.gemini_fallback_models,
        transport=transport,
    )
    gw = ModelGateway(
        live_settings,
        adapters={"gemini": gemini_adapter},
        decision_adapter=decision_adapter,
    )
    assert gw._resolve_model("parse_screenshot", "gemini") == "gemini-3-flash-preview"

    custom_vis_gw = ModelGateway(
        Settings(
            _env_file=None,
            environment="test",
            gemini_vision_model="gemini-3.5-flash-lite",
        )
    )
    assert custom_vis_gw._resolve_model("parse_screenshot", "gemini") == "gemini-3.5-flash-lite"

    # Global circle query -> radar recommends "high", but default gemini_max_thinking_level="low" clamps to "low"!
    rec_id = uuid5(_NS, "rec1")
    scope = UserScope(new_id())
    global_payload = CompanionChatInput(
        person_id=new_id(),
        person_name="全局友圈",
        tier=Tier.CRYSTAL,
        is_global_scope=True,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="【小鹿】一点香菜都不吃",
            )
        ],
        user_message="周末想约小鹿和阿哲聚餐，吃什么合适？",
    )
    await gw.generate_companion_reply(scope=scope, payload=global_payload, is_global_scope=True)
    assert seen_chat_bodies[-1]["model"] == "gemini-3-flash-preview"
    assert seen_chat_bodies[-1]["reasoning_effort"] == "low"

    # GeminiDecisionAdapter MUST memoize 401/403 on the VERY FIRST hit (even with custom transport)!
    await decision_adapter.assess_turn("第二次调用不该再打网络", tier=Tier.CRYSTAL, is_global=False)
    await decision_adapter.assess_turn("第三次调用同样零网络延迟", tier=Tier.GOLD, is_global=True)
    assert decision_hits == 1


def test_part2_15_17_colloquial_zh_hans_asr_prompt_and_wake_word_hotword_shield() -> None:
    reg = PromptRegistry()
    rendered = reg.render(
        "transcribe_audio",
        language="zh-CN",
        known_person_names_json=["小鹿", "阿哲", "陈默", "周总监"],
    )
    text = rendered.rendered_text
    assert "简体中文" in text
    assert "繁體" in text or "繁体" in text
    for wake in ("丘比特", "心络", "银箭", "金箭", "水晶箭"):
        assert wake in text
    assert "诶丘比特" in text
    assert "嘛" in text and "吗？" in text
    for term in (
        "Livehouse",
        "Bistro",
        "Citywalk",
        "坂本龙一",
        "首版黑胶",
        "瑰夏手冲咖啡豆",
        "归夏舍",
    ):
        assert term in text

    # Wake-word protection rule MUST appear BEFORE `<known_person_names>` contact hotwords!
    assert text.index("诶丘比特") < text.index("陈默")

    # `_build_transcribe_user_prompt` strips colliding hotwords (e.g. "秋比特", "银剑") while keeping real contacts
    req = AdapterCallRequest(
        task="transcribe",
        model="gemini-3-flash-preview",
        prompt="请转写音频。",
        custom_vocabulary=("秋比特", "银剑", "小鹿", "阿哲", "陈默", "周总监"),
    )
    built = _build_transcribe_user_prompt(req)
    assert "诶丘比特" in built
    assert "简体中文" in built
    assert "秋比特" not in built
    assert "银剑" not in built
    for friend in ("小鹿", "阿哲", "陈默", "周总监"):
        assert friend in built
    assert built.index("诶丘比特") < built.index("陈默")


def test_part2_03_14_17_extract_contracts_anti_phantom_multi_person_chenmo_question_tolerance_and_silver_evidence() -> (
    None
):
    # 1. ExtractRecordOutput bidirectional suggest_new_person <-> suggest_new_persons sync
    single_out = ExtractRecordOutput(suggest_new_person="阿泽")
    assert single_out.suggest_new_person == "阿泽"
    assert single_out.suggest_new_persons == ["阿泽"]

    multi_out = ExtractRecordOutput(suggest_new_persons=["陈默", "阿哲"])
    assert multi_out.suggest_new_person == "陈默"
    assert multi_out.suggest_new_persons == ["陈默", "阿哲"]

    # 2. Prompt guardrails in prompts/extract_record.md
    reg = PromptRegistry()
    ext_prompt = reg.get("extract_record").body
    assert "复古胶片相机的主人" in ext_prompt
    assert "陈默" in ext_prompt
    assert "戒冰饮" in ext_prompt or "冰饮戒了吗" in ext_prompt
    assert "留痕" in ext_prompt and "排期" in ext_prompt

    # 3. Anti-phantom person descriptor stripping in normalize_extract_record_output
    phantom_payload = ExtractRecordInput(
        text="顺便记一下，那台复古胶片相机借我玩几天，改天洗出来还给人家，店老板还送了一卷胶卷。",
        current_date="2027-01-01",
        route_mode="global",
        input_source="voice",
        known_persons=[],
    )
    phantom_raw = ExtractRecordOutput(
        needs_disambiguation=True,
        suggest_new_person="复古胶片相机的主人",
        suggest_new_persons=["复古胶片相机的主人", "店老板"],
        persons=[
            ExtractedPersonCandidate(
                mention="复古胶片相机的主人",
                matched_person_id=None,
                is_new_person=True,
                confidence=0.82,
            ),
            ExtractedPersonCandidate(
                mention="店老板",
                matched_person_id=None,
                is_new_person=True,
                confidence=0.75,
            ),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="复古胶片相机的主人",
                person_id=None,
                fact_type=FactType.EVENT,
                title="借胶片相机",
                content="把复古胶片相机借给我玩几天",
            )
        ],
    )
    phantom_norm = normalize_extract_record_output(phantom_payload, phantom_raw)
    assert phantom_norm.suggest_new_person is None
    assert phantom_norm.suggest_new_persons == []
    assert phantom_norm.persons == []
    assert all(
        "的主人" not in f.person_mention and f.person_mention != "店老板"
        for f in phantom_norm.facts
    )

    # Kinship titles (`妈妈`, `外婆`) and surname+title (`周总监`, `王老师`, `张学长`) MUST NEVER be stripped!
    valid_titles_raw = ExtractRecordOutput(
        suggest_new_persons=["周总监", "王老师", "张学长", "外婆"],
        persons=[
            ExtractedPersonCandidate(mention="周总监", is_new_person=True),
            ExtractedPersonCandidate(mention="王老师", is_new_person=True),
            ExtractedPersonCandidate(mention="张学长", is_new_person=True),
            ExtractedPersonCandidate(mention="外婆", is_new_person=True),
        ],
    )
    valid_titles_norm = normalize_extract_record_output(
        ExtractRecordInput(
            text="今天拜访了周总监、王老师、张学长和外婆。",
            current_date="2027-01-01",
        ),
        valid_titles_raw,
    )
    assert valid_titles_norm.suggest_new_persons == ["周总监", "王老师", "张学长", "外婆"]

    # 4. Zero Multi-Person Erasure (`陈默` + `阿哲` Rule)
    azhe = _kp("azhe", "阿哲", tier=Tier.CRYSTAL)
    chenmo_payload = ExtractRecordInput(
        text=(
            "我刚才和陈默刚通了个电话，商量阿哲1月15号过生日的事，"
            "准备大家凑钱买张坂本龙一的首版黑胶送给他当惊喜，陈默说他自带刚烘好的瑰夏手冲咖啡豆。"
        ),
        current_date="2027-01-01",
        route_mode="global",
        input_source="voice",
        known_persons=[azhe],
    )
    # Simulate LLM attaching everything only to `阿哲` and forgetting `陈默`
    chenmo_dropped_raw = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="阿哲", matched_person_id=azhe.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="阿哲",
                person_id=azhe.person_id,
                fact_type=FactType.DATE,
                trigger_date="2027-01-15",
                title="阿哲生日",
                content="阿哲1月15号过生日",
            ),
            ExtractedFactItem(
                person_mention="阿哲",
                person_id=azhe.person_id,
                fact_type=FactType.WISH,
                title="坂本龙一首版黑胶",
                content="准备凑钱买坂本龙一的首版黑胶送给阿哲当惊喜",
            ),
        ],
    )
    chenmo_norm = normalize_extract_record_output(chenmo_payload, chenmo_dropped_raw)
    assert "陈默" in chenmo_norm.suggest_new_persons
    assert chenmo_norm.suggest_new_person == "陈默"
    assert any(p.mention == "陈默" and p.is_new_person for p in chenmo_norm.persons)
    assert any(f.person_mention == "陈默" for f in chenmo_norm.facts)
    assert any(f.person_id == azhe.person_id for f in chenmo_norm.facts)

    # 5. Colloquial ASR Question-Mark Tolerance (`"她最近把冰饮戒了吗？"`)
    xiaolu = _kp("xiaolu", "小鹿", tier=Tier.CRYSTAL)
    ice_payload = ExtractRecordInput(
        text="今天跟小鹿聊毕业旅行，笑死，她最近把冰饮戒了吗？而且一点香菜都不吃。",
        current_date="2027-01-01",
        route_mode="current",
        scoped_person_id=xiaolu.person_id,
        scoped_person_tier=Tier.CRYSTAL,
        input_source="voice",
        known_persons=[xiaolu],
    )
    # Simulate LLM dropping the `吗？` clause and only returning cilantro taboo
    ice_raw = ExtractRecordOutput(
        scoped_person_locked=True,
        persons=[ExtractedPersonCandidate(mention="小鹿", matched_person_id=xiaolu.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="小鹿",
                person_id=xiaolu.person_id,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                title="不吃香菜",
                content="一点香菜都不吃",
            )
        ],
    )
    ice_norm = normalize_extract_record_output(ice_payload, ice_raw)
    assert any(
        "冰饮" in f.content
        and f.fact_type in (FactType.TABOO, FactType.PREFERENCE)
        and f.polarity is Polarity.NEGATIVE
        for f in ice_norm.facts
    )

    # 6. Silver Workplace Self-Protection Evidence (`周总监`)
    zhou_dir = _kp("zhou_dir", "周总监", tier=Tier.SILVER, role_tag="总监")
    silver_payload = ExtractRecordInput(
        text=(
            "记一笔周总监，今晚十一点半突然在群里推翻之前确认好的方案，要求明早九点前重做。"
            "我已经发正式邮件抄送项目组留痕，明确按原定排期走了。"
        ),
        current_date="2027-01-01",
        route_mode="current",
        scoped_person_id=zhou_dir.person_id,
        scoped_person_tier=Tier.SILVER,
        input_source="voice",
        known_persons=[zhou_dir],
    )
    silver_raw = ExtractRecordOutput(
        scoped_person_locked=True,
        persons=[ExtractedPersonCandidate(mention="周总监", matched_person_id=zhou_dir.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="周总监",
                person_id=zhou_dir.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEGATIVE,
                title="深夜推翻方案要求重做",
                content="周总监深夜十一点半突然在群里推翻之前确认好的方案，要求明早九点前重做",
            )
        ],
    )
    silver_norm = normalize_extract_record_output(silver_payload, silver_raw)
    joined_silver_facts = " ".join(f.content for f in silver_norm.facts)
    assert "邮件" in joined_silver_facts and "留痕" in joined_silver_facts
    assert "原定排期" in joined_silver_facts


def test_part2_18_spoken_temporal_self_correction_in_chinese_temporal_and_extract_normalizer() -> (
    None
):
    tz_sh = ZoneInfo("Asia/Shanghai")
    # Friday 2027-01-01 -> next Friday is 2027-01-08, next Saturday is 2027-01-09
    ref_fri = datetime(2027, 1, 1, 14, 0, 0, tzinfo=tz_sh)

    res_trip = resolve_chinese_colloquial_time(
        "她打算去大理待一周，说是下周五，哦不对，是下周六出发",
        reference_now=ref_fri,
    )
    assert res_trip is not None
    assert res_trip.date().isoformat() == "2027-01-09"

    res_bday = resolve_chinese_colloquial_time(
        "阿哲生日是1月14号，说错了，其实是1月15号",
        reference_now=ref_fri,
    )
    assert res_bday is not None
    assert res_bday.date().isoformat() == "2027-01-15"

    res_trailing_not = resolve_chinese_colloquial_time(
        "说是下周五，哦不对，是下周六出发，不是坐高铁是直飞",
        reference_now=ref_fri,
    )
    assert res_trailing_not is not None
    assert res_trailing_not.date().isoformat() == "2027-01-09"

    # Monday 2027-01-04 -> "下周三不对周四晚八点" inherits "下周" -> 2027-01-14 20:00
    ref_mon = datetime(2027, 1, 4, 10, 0, 0, tzinfo=tz_sh)
    res_inherit = resolve_chinese_colloquial_time(
        "约好下周三，不对，周四晚八点打羽毛球",
        reference_now=ref_mon,
    )
    assert res_inherit is not None
    assert res_inherit.date().isoformat() == "2027-01-14"
    assert res_inherit.hour == 20

    for marker in ("改到", "改成", "应该是", "更正一下", "不是"):
        res_m = resolve_chinese_colloquial_time(
            f"原定下周五，{marker}下周六上午十点出发",
            reference_now=ref_fri,
        )
        assert res_m is not None
        assert res_m.date().isoformat() == "2027-01-09"
        assert res_m.hour == 10

    # Normalizer repairs both raw self-correction content AND prematurely extracted pre-correction Friday date
    xiaolu = _kp("xiaolu", "小鹿", tier=Tier.CRYSTAL)
    trip_payload = ExtractRecordInput(
        text="今天跟小鹿在街角一家Bistro聊毕业旅行，她打算去大理待一周，说是下周五，哦不对，是下周六出发。",
        current_date="2027-01-01",
        route_mode="global",
        input_source="voice",
        known_persons=[xiaolu],
    )
    wrong_friday_raw = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="小鹿", matched_person_id=xiaolu.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="小鹿",
                person_id=xiaolu.person_id,
                fact_type=FactType.EVENT,
                trigger_date="2027-01-08",  # Wrong pre-correction Friday!
                title="大理毕业旅行",
                content="小鹿打算去大理毕业旅行，说是下周五，哦不对，是下周六出发",
            )
        ],
    )
    norm_trip = normalize_extract_record_output(trip_payload, wrong_friday_raw)
    assert norm_trip.facts[0].trigger_date == "2027-01-09"

    # Even if LLM summarized content onto "下周五" (omitting the self-correction clause in fact.content):
    premature_summary_raw = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="小鹿", matched_person_id=xiaolu.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="小鹿",
                person_id=xiaolu.person_id,
                fact_type=FactType.EVENT,
                trigger_date="2027-01-08",
                title="大理毕业旅行",
                content="小鹿计划下周五出发去大理待一周",
            )
        ],
    )
    norm_premature = normalize_extract_record_output(trip_payload, premature_summary_raw)
    assert norm_premature.facts[0].trigger_date == "2027-01-09"


def test_cjk_wedged_me_first_person_prose_and_dateless_date_downgrade() -> None:
    from mindweave.modules.capture.domain.voice_fusion import normalize_to_simplified_zh

    assert (
        normalize_to_simplified_zh("临走阿哲还把他那台复古胶片相机借 me 玩几天")
        == "临走阿哲还把他那台复古胶片相机借我玩几天"
    )
    assert (
        normalize_to_simplified_zh("去 Livehouse 和 Bistro 逛逛") == "去 Livehouse 和 Bistro 逛逛"
    )

    azhe = KnownPersonRef(person_id=new_id(), display_name="阿哲", tier=Tier.CRYSTAL)
    chenmo = KnownPersonRef(person_id=new_id(), display_name="陈默", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text="临走阿哲把复古胶片相机借我玩几天；刚跟陈默通电话商量阿哲过生日凑钱买礼物的事。",
        current_date="2027-01-01",
        route_mode="global",
        input_source="voice",
        known_persons=[azhe, chenmo],
    )
    raw = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(mention="阿哲", matched_person_id=azhe.person_id),
            ExtractedPersonCandidate(mention="陈默", matched_person_id=chenmo.person_id),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="阿哲",
                person_id=azhe.person_id,
                fact_type=FactType.PROMISE,
                content="把他的复古胶片相机借给用户玩几天",
            ),
            ExtractedFactItem(
                person_mention="陈默",
                person_id=chenmo.person_id,
                fact_type=FactType.DATE,
                trigger_date=None,
                content="刚跟陈默通电话商量阿哲过生日凑钱买礼物的事",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    by_person = {f.person_mention: f for f in norm.facts}
    assert by_person["阿哲"].content == "把他的复古胶片相机借给我玩几天"
    assert by_person["陈默"].fact_type == FactType.EVENT
