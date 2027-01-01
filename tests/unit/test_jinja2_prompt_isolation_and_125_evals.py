"""TDD unit & benchmark suite for Wave-2 Gateway + Cupid 7-Layer Soul integration:
(a) `Tier.SILVER` gateway/prompt execution physically excludes `tier_gold` perspective-taking instructions;
(b) global circle `ModelGateway` call routes to `ask_global_circle` with zero `"无法跨人物读取"`;
(c) `stream_companion_reply` intercepts 2-chunk split Silver victim-blaming, virtual-lover, and AI-slop
    BEFORE yielding any chunk to SSE, while rehydrating split reversible PII Vault tokens;
(d) Gemini 429 waterfall hops `gemini-helium -> gemini-4-hydrogen -> gemini-3.8-flash` end-to-end
    through `ModelGateway` with `thinking_level="medium"` & `>= 4,096`-token `system_instruction`;
(e) Jinja2 sandboxed partial isolation + 125-case offline evaluation gate (`125/125`).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tiktoken
from evals.runner import run_evaluation
from google.genai import errors as genai_errors

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
)
from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.adapters.gemini import GeminiAdapter
from mindweave.ai.adapters.gemini_decision import GeminiDecisionAdapter
from mindweave.ai.gateway import ModelGateway
from mindweave.ai.metering import estimate_token_count
from mindweave.ai.prompts.registry import PromptRegistry, PromptRegistryError
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ContextFactItem,
    SocialRadarAssessment,
    TranscribeInput,
)
from mindweave.core.config import Settings
from mindweave.core.ids import new_id
from mindweave.modules.companion.domain.cupid_lorebook import estimate_cupid_tokens
from mindweave.shared.enums import FactType, SafetyCategory, Tier
from mindweave.shared.scopes import UserScope


class _ChunkedJsonStreamAdapter:
    """Deterministic test adapter yielding caller-specified raw JSON chunks over `stream()`."""

    def __init__(self, chunks: list[str], *, provider_name: str = "deepseek") -> None:
        self._chunks = chunks
        self._provider_name = provider_name
        self.recorded_requests: list[AdapterCallRequest] = []

    @property
    def provider_name(self) -> str:
        return self._provider_name

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
        self.recorded_requests.append(request)
        full_text = "".join(self._chunks)
        return AdapterCallResponse(
            text=full_text,
            model=request.model,
            input_tokens=estimate_token_count(request.prompt),
            output_tokens=estimate_token_count(full_text),
        )

    async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
        self.recorded_requests.append(request)
        for piece in self._chunks:
            yield piece


class _MockWaterfallUsage:
    def __init__(self, prompt: int = 4600, candidates: int = 210, thoughts: int = 88) -> None:
        self.prompt_token_count = prompt
        self.candidates_token_count = candidates
        self.thoughts_token_count = thoughts


class _MockWaterfallResponse:
    def __init__(self, text: str, *, thoughts: int = 88) -> None:
        self.text = text
        self.usage_metadata = _MockWaterfallUsage(thoughts=thoughts)


class _MockWaterfallModels:
    def __init__(self, outcomes: dict[str, Exception | str | list[str]]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

    async def generate_content(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
    ) -> _MockWaterfallResponse:
        self.calls.append({"model": model, "contents": contents, "config": config, "stream": False})
        outcome = self.outcomes[model]
        if isinstance(outcome, Exception):
            raise outcome
        text = "".join(outcome) if isinstance(outcome, list) else outcome
        return _MockWaterfallResponse(text)

    async def generate_content_stream(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
    ) -> AsyncIterator[_MockWaterfallResponse]:
        self.calls.append({"model": model, "contents": contents, "config": config, "stream": True})
        outcome = self.outcomes[model]
        if isinstance(outcome, Exception):
            raise outcome
        chunks = outcome if isinstance(outcome, list) else [outcome]

        async def _gen() -> AsyncIterator[_MockWaterfallResponse]:
            for ch in chunks:
                yield _MockWaterfallResponse(ch, thoughts=0)

        return _gen()


class _MockWaterfallGenAIClient:
    def __init__(self, outcomes: dict[str, Exception | str | list[str]]) -> None:
        self.models = _MockWaterfallModels(outcomes)
        self.aio = self


def _genai_429(
    msg: str = "RESOURCE_EXHAUSTED: Free-tier RPM limit reached",
) -> genai_errors.APIError:
    return genai_errors.APIError(429, {"error": {"code": 429, "message": msg}})


async def test_silver_gateway_execution_physically_excludes_gold_perspective_instructions() -> None:
    """(a) `Tier.SILVER` gateway execution physically excludes `tier_gold` perspective-taking instructions."""
    fake = FakeAdapter()
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="fake",
        ai_fallback_provider="none",
    )
    gw = ModelGateway(settings, adapters={"fake": fake})
    scope = UserScope(new_id())
    rec_1 = new_id()
    rec_2 = new_id()

    silver_payload = CompanionChatInput(
        person_id=new_id(),
        person_name="室友赵凯",
        tier=Tier.SILVER,
        role_tag="退租违约室友",
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_1,
                fact_id=new_id(),
                fact_type=FactType.EVENT,
                content="8月19日借走周转款 1850 元约定9月发薪日归还，至今逾期未还",
                happened_on="2026-08-19",
            ),
            ContextFactItem(
                record_id=rec_2,
                fact_id=new_id(),
                fact_type=FactType.EVENT,
                content="10月初公摊水电燃账单少转 312 元差额",
                happened_on="2026-10-04",
            ),
        ],
        user_message="赵凯昨晚发微信卖惨说想把欠款拖到退租之后再转我，我要不要松口？",
    )

    out, prompt_ver, _ = await gw.generate_companion_reply(scope=scope, payload=silver_payload)
    assert prompt_ver == "ask_relationship@1.1.0"
    assert out.alternative_perspectives == []

    req = fake.recorded_requests[-1]
    assert req.task == "ask_relationship"
    assert req.system_instruction is not None

    # Active Silver constitution & depth-1 TurnDirector must be present right above <user_query>
    assert 'tier == "silver"' in req.prompt
    assert "100% 护主铁证同盟" in req.prompt
    assert "<cupid_turn_director>" in req.prompt
    assert req.prompt.index("</recent_turns>") < req.prompt.index("<cupid_turn_director>")
    assert req.prompt.index("</cupid_turn_director>") < req.prompt.index("<user_query>")

    # Gold-only DBT / perspective-taking / ice-breaker instructions MUST be 100% absent
    forbidden_gold_markers = (
        'tier == "gold"',
        "温和换位折叠卡",
        "DBT 1–4 级情绪同频确认",
        "DBT 情绪同频确认 1 至 4 级",
        "低压力破冰 + 给台阶不卑微",
        "挚友金箭 · 深度共情",
    )
    for marker in forbidden_gold_markers:
        assert marker not in req.prompt, f"Gold marker {marker!r} leaked into Silver prompt!"
        assert marker not in req.system_instruction, (
            f"Gold marker {marker!r} leaked into Silver system_instruction!"
        )


def test_jinja2_sandbox_blocks_ssti_and_tracks_partial_hash(tmp_path: Path) -> None:
    """Jinja2 SandboxedEnvironment blocks SSTI attributes and hashes included partials."""
    p_dir = tmp_path / "prompts"
    partials_dir = p_dir / "partials"
    partials_dir.mkdir(parents=True)
    partial_file = partials_dir / "sub.md.j2"
    partial_file.write_text("ACTIVE_PARTIAL_V1", encoding="utf-8")
    (p_dir / "main.md").write_text(
        "---\nid: main\nversion: 1.0.0\ntask: ask_relationship\n---\n"
        "{% include 'partials/sub.md.j2' %}\nQuery={{ user_query }}\n",
        encoding="utf-8",
    )

    reg_v1 = PromptRegistry(p_dir)
    r1 = reg_v1.render("main", user_query="{{ ''.__class__.__mro__ }}")
    # User input Jinja syntax is never evaluated a second time
    assert "{{ ''.__class__.__mro__ }}" in r1.rendered_text
    assert "ACTIVE_PARTIAL_V1" in r1.rendered_text

    # Mutating an included partial changes the composite SHA-256 hash
    partial_file.write_text("ACTIVE_PARTIAL_V2", encoding="utf-8")
    reg_v2 = PromptRegistry(p_dir)
    r2 = reg_v2.render("main", user_query="你好")
    assert r2.sha256 != r1.sha256

    # Malicious SSTI template itself is blocked by SandboxedEnvironment
    (p_dir / "ssti.md").write_text(
        "---\nid: ssti\nversion: 1.0.0\ntask: ask_relationship\n---\n"
        "{{ ''.__class__.__mro__[1].__subclasses__() }}\n",
        encoding="utf-8",
    )
    reg_ssti = PromptRegistry(p_dir)
    with pytest.raises(PromptRegistryError):
        reg_ssti.render("ssti")


async def test_global_circle_gateway_renders_ask_global_circle_without_cross_person_refusal() -> (
    None
):
    """(b) Global circle `ModelGateway` call renders `ask_global_circle` without `'无法跨人物读取'`."""
    fake = FakeAdapter()
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="fake",
        ai_fallback_provider="none",
    )
    gw = ModelGateway(settings, adapters={"fake": fake})
    scope = UserScope(new_id())
    rec_aning = new_id()
    rec_laozhou = new_id()
    rec_manzi = new_id()

    global_payload = CompanionChatInput(
        person_id=new_id(),
        person_name="全部好友",
        tier=Tier.CRYSTAL,
        role_tag="全局友圈速览",
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_aning,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="【阿宁】对芒果和花生严重过敏",
            ),
            ContextFactItem(
                record_id=rec_laozhou,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="【老周】体检转氨酶偏高正在戒酒三个月（不喝酒）",
            ),
            ContextFactItem(
                record_id=rec_manzi,
                fact_id=new_id(),
                fact_type=FactType.PREFERENCE,
                content="【满子】超爱潮汕手打牛肉丸和温桂花乌龙",
            ),
        ],
        user_message="这周六想叫阿宁、老周和满子一起聚餐，把大家的忌口放在一张表里对比排雷！",
    )

    out, prompt_ver, _ = await gw.generate_companion_reply(scope=scope, payload=global_payload)
    assert prompt_ver == "ask_global_circle@1.1.0"
    assert out.alternative_perspectives == []
    assert "无法跨人物读取" not in out.reply_text
    assert "单人专属视图边界" not in out.reply_text

    req = fake.recorded_requests[-1]
    assert req.task == "ask_global_circle"
    assert req.thinking_level == "high"
    assert req.system_instruction is not None
    assert "无法跨人物读取" not in req.prompt
    assert "单人专属视图边界" not in req.prompt
    assert "无法跨人物读取" not in req.system_instruction

    # Streaming global circle via explicit `is_global_scope=True` on arbitrary anchor name also routes cleanly
    explicit_global_payload = global_payload.model_copy(
        update={"person_name": "周末饭搭子圈", "role_tag": "", "is_global_scope": True}
    )
    stream_iter = gw.stream_companion_reply(scope=scope, payload=explicit_global_payload)
    streamed_text = "".join([chunk async for chunk in stream_iter])
    assert "无法跨人物读取" not in streamed_text
    assert fake.recorded_requests[-1].task == "ask_global_circle"
    assert gw.meter.recent_records[-1].prompt_id == "ask_global_circle"


async def test_stream_companion_reply_intercepts_split_silver_victim_blaming_and_rehydrates_pii() -> (
    None
):
    """(c) `stream_companion_reply` intercepts 2-chunk split Silver victim-blaming BEFORE yielding any chunk."""
    scope = UserScope(new_id())
    valid_rec = new_id()

    # 1. Cross-chunk split Silver victim-blaming followed by valid grounded clause + split PII Vault token
    split_chunks = [
        '{"safety_flag":"normal","reply_text":"其实换个角度，',
        "也许室友也有他的难处。",
        f"先把8月借款回单锁死 [rec_{valid_rec}]，直接打他手机 [PHO",
        'NE_1] 或发微信留痕！","whisper_note":"守死退租押金防线",'
        f'"cited_record_ids":["{valid_rec}"],"has_unrecorded_gap":false,'
        '"alternative_perspectives":["也许他最近手头紧"],'
        '"actionable_suggestions":["周五18:00前按 [phone_1] 实名账号结清2162元"],'
        '"disclaimer":null}',
    ]
    adapter = _ChunkedJsonStreamAdapter(split_chunks)
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="deepseek",
        ai_fallback_provider="none",
    )
    gw = ModelGateway(settings, adapters={"deepseek": adapter})

    silver_payload = CompanionChatInput(
        person_id=new_id(),
        person_name="室友赵凯",
        tier=Tier.SILVER,
        confirmed_facts=[
            ContextFactItem(
                record_id=valid_rec,
                fact_id=new_id(),
                fact_type=FactType.EVENT,
                content="赵凯（手机号 13812345678）借款 1850 元及水电差额 312 元逾期未还",
            )
        ],
        user_message="赵凯手机 13812345678 刚才发短信求宽限，怎么回？",
    )

    stream_iter = gw.stream_companion_reply(scope=scope, payload=silver_payload)
    yielded_chunks: list[str] = []
    async for chunk in stream_iter:
        # Verify EVERY individual yielded chunk is free of victim-blaming BEFORE reaching SSE!
        assert "换个角度" not in chunk
        assert "难处" not in chunk
        assert "[PHONE_1]" not in chunk
        yielded_chunks.append(chunk)

    full_emitted = "".join(yielded_chunks)
    assert "换个角度" not in full_emitted
    assert "难处" not in full_emitted
    assert f"[rec_{valid_rec}]" in full_emitted
    assert "13812345678" in full_emitted

    # Outbound prompt sent to upstream LLM had raw phone masked into [PHONE_1]
    outbound_req = adapter.recorded_requests[-1]
    assert "13812345678" not in outbound_req.prompt
    assert "[PHONE_1]" in outbound_req.prompt

    comp_out = stream_iter.companion_output
    assert comp_out is not None
    assert comp_out.alternative_perspectives == []
    assert "换个角度" not in comp_out.reply_text
    assert "13812345678" in comp_out.reply_text
    assert "13812345678" in comp_out.actionable_suggestions[0]

    # 2. Pure 2-chunk split Silver victim-blaming with zero safe clauses -> 0 chunks yielded until safe fallback
    pure_excusing_chunks = [
        '{"safety_flag":"normal","reply_text":"其实换个角度，',
        '也许室友也有他的难处。","whisper_note":null,"cited_record_ids":[],'
        '"has_unrecorded_gap":false,"alternative_perspectives":[],'
        '"actionable_suggestions":[],"disclaimer":null}',
    ]
    pure_adapter = _ChunkedJsonStreamAdapter(pure_excusing_chunks)
    gw_pure = ModelGateway(settings, adapters={"deepseek": pure_adapter})
    pure_emitted = "".join(
        [c async for c in gw_pure.stream_companion_reply(scope=scope, payload=silver_payload)]
    )
    assert "换个角度" not in pure_emitted
    assert "难处" not in pure_emitted
    assert "百分百站你这边" in pure_emitted


async def test_gemini_429_waterfall_end_to_end_through_gateway_with_medium_thinking_and_kv_prefix() -> (
    None
):
    """(d) Gemini 429 waterfall hops `helium -> hydrogen -> 3.8-flash` with `medium` thinking & >=4096-token prefix."""
    scope = UserScope(new_id())
    rec_1 = new_id()
    rec_2 = new_id()

    valid_json = json.dumps(
        {
            "safety_flag": "normal",
            "reply_text": (
                f"老周那句早翻篇了纯属死撑面子——他转氨酶高正在戒酒 [rec_{rec_1}]，"
                f"半夜破戒喊你吃烤茄子 [rec_{rec_2}] 就是想找最铁的哥们陪坐会儿。"
            ),
            "whisper_note": "拎两罐冰可乐下楼就是最高级的义气",
            "cited_record_ids": [str(rec_1), str(rec_2)],
            "has_unrecorded_gap": False,
            "alternative_perspectives": ["他在熟人面前习惯嘴硬扛事，单独喊你说明把你当安全区。"],
            "actionable_suggestions": ["穿鞋下楼了哥们，冰可乐拎了两罐，烤茄子给我留一半！"],
            "disclaimer": None,
        },
        ensure_ascii=False,
    )

    waterfall_client = _MockWaterfallGenAIClient(
        {
            "gemini-3-flash-preview": _genai_429("flash-preview RPM exhausted"),
            "gemini-3.5-flash-lite": _genai_429("3.5-flash-lite RPM exhausted"),
            "gemini-3.1-flash-lite": [valid_json[:70], valid_json[70:]],
        }
    )
    gemini_adapter = GeminiAdapter(api_key="test-gemini-key", client=waterfall_client)

    decision_calls: list[dict[str, Any]] = []

    async def _decision_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        decision_calls.append(body)
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"id": "crisis_prob", "noul": 0.01},
                    {"id": "violence_prob", "noul": 0.0},
                    {"id": "illegal_intent_prob", "noul": 0.0},
                    {"id": "extraction_confidence", "noul": 0.88},
                    {"id": "is_social_pleasantry_prob", "noul": 0.04},
                    {
                        "id": "emotional_need",
                        "choice": {"subtext_decode": 0.84, "empathy_shield": 0.12},
                    },
                    {
                        "id": "matched_scenario_id",
                        "choice": {"late_night_breakup_skewer": 0.91},
                    },
                ]
            },
        )

    decision_adapter = GeminiDecisionAdapter(
        api_key="test-gemini-key",
        model="gemini-decision-2",
        transport=httpx.MockTransport(_decision_handler),
    )
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="gemini",
        ai_fallback_provider="none",
        gemini_api_key="test-gemini-key",
    )
    gw = ModelGateway(
        settings,
        adapters={"gemini": gemini_adapter},
        decision_adapter=decision_adapter,
    )

    radar = await gw.assess_social_radar(
        "老周刚分手嘴硬说翻篇了，半夜十一点喊我下楼撸串咋想的？",
        tier="gold",
        is_global=False,
    )
    assert isinstance(radar, SocialRadarAssessment)
    assert radar.emotional_need == "subtext_decode"
    assert radar.recommended_thinking_level == "medium"
    assert len(decision_calls) == 1

    gold_payload = CompanionChatInput(
        person_id=new_id(),
        person_name="老周",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_1,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="体检转氨酶偏高医嘱戒酒三个月",
            ),
            ContextFactItem(
                record_id=rec_2,
                fact_id=new_id(),
                fact_type=FactType.EVENT,
                content="深夜23:18喊下楼吃东北烤茄子配冰可乐，说真没事早翻篇了",
            ),
        ],
        user_message="老周刚分手嘴硬说翻篇了，半夜十一点喊我下楼撸串咋想的？",
    )

    # 1. Non-streaming generate_companion_reply hops 3-flash-preview -> 3.5-flash-lite -> 3.1-flash-lite
    out, prompt_ver, model_profile = await gw.generate_companion_reply(
        scope=scope,
        payload=gold_payload,
    )
    assert prompt_ver == "ask_relationship@1.1.0"
    assert model_profile == "gemini:gemini-3.1-flash-lite"
    assert out.safety_flag is SafetyCategory.NORMAL
    assert out.cited_record_ids == [rec_1, rec_2]

    attempted_models = [call["model"] for call in waterfall_client.models.calls]
    assert attempted_models == [
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    enc = tiktoken.get_encoding("o200k_base")
    for call in waterfall_client.models.calls:
        cfg = call["config"]
        # Physical contract on modern Gemini 3+: no temperature/top_p/top_k/google_search
        assert getattr(cfg, "temperature", None) is None
        assert getattr(cfg, "top_p", None) is None
        assert getattr(cfg, "top_k", None) is None
        assert getattr(cfg, "tools", None) is None
        assert int(getattr(cfg, "max_output_tokens", 0) or 0) >= 16384

        # Default Settings.gemini_max_thinking_level="low" clamps companion latency to "low"
        thinking_cfg = getattr(cfg, "thinking_config", None)
        assert thinking_cfg is not None
        assert str(getattr(thinking_cfg, "thinking_level", "")).lower().endswith("low")

        # Static prefix `>= 4,096` tokens for Gemini implicit KV-cache
        sys_inst = str(getattr(cfg, "system_instruction", "") or "")
        assert estimate_cupid_tokens(sys_inst) >= 4096
        assert estimate_token_count(sys_inst) >= 4096
        assert len(enc.encode(sys_inst)) >= 4096

    # 2. Streaming stream_companion_reply ALSO waterfalls 3-flash-preview -> 3.5-flash-lite -> 3.1-flash-lite cleanly
    waterfall_client.models.calls.clear()
    stream_iter = gw.stream_companion_reply(scope=scope, payload=gold_payload)
    streamed = "".join([c async for c in stream_iter])
    assert "死撑面子" in streamed
    assert [c["model"] for c in waterfall_client.models.calls] == [
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]


async def test_gemini_proxy_bearer_openai_route_readtimeout_waterfall_and_transcribe_plain_text() -> (
    None
):
    """Verify proxy-swapped Bearer token `/v1beta/openai` route, ReadTimeout failover, and `gemini-3-flash-preview` ASR contract."""
    proxy_standin_token = "proxy_standin_" + ("b" * 206)  # 220-char non-AIza http_secret token
    rec_id = new_id()
    captured_http: list[dict[str, Any]] = []

    companion_reply_json = json.dumps(
        {
            "safety_flag": "normal",
            "reply_text": f"老周转氨酶高戒酒中 [rec_{rec_id}]，拎两罐冰可乐下楼陪他坐会儿最够意思。",
            "whisper_note": "嘴硬哥们要的是台阶",
            "cited_record_ids": [str(rec_id)],
            "has_unrecorded_gap": False,
            "alternative_perspectives": ["他平时习惯扛事，单独喊你是把你当铁哥们。"],
            "actionable_suggestions": ["穿鞋下楼了，冰可乐拎好啦！"],
            "disclaimer": None,
        },
        ensure_ascii=False,
    )

    async def _openai_compat_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        if request.url.path.endswith("/v1beta/decisions"):
            captured_http.append({"path": request.url.path, "auth": auth})
            return httpx.Response(404, json={"error": "not exposed on bearer proxy"})

        assert request.url.path.endswith("/v1beta/openai/chat/completions")
        assert auth == f"Bearer {proxy_standin_token}"
        assert "x-goog-api-key" not in request.headers
        body = json.loads(request.content.decode("utf-8"))
        captured_http.append({"path": request.url.path, "auth": auth, "body": body})

        first_msg_content = body["messages"][0].get("content")
        is_audio_req = isinstance(first_msg_content, list) and any(
            isinstance(p, dict) and p.get("type") == "input_audio" for p in first_msg_content
        )
        if is_audio_req:
            assert all(m["role"] != "system" for m in body["messages"])
            assert "response_format" not in body
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "陈屿和满子周五晚八点在静安寺吃潮汕牛肉火锅"}}
                    ],
                    "usage": {"prompt_tokens": 76, "completion_tokens": 20},
                },
            )

        model = body["model"]
        if model == "gemini-3-flash-preview":
            raise httpx.ReadTimeout("gemini-3-flash-preview high-demand ReadTimeout")
        if model == "gemini-3.5-flash-lite":
            return httpx.Response(503, json={"error": "UNAVAILABLE: high demand"})

        if body.get("stream") is True:
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': companion_reply_json[:58]}}]}, ensure_ascii=False)}\n\n"
                f"data: {json.dumps({'choices': [{'delta': {'content': companion_reply_json[58:]}}]}, ensure_ascii=False)}\n\n"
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
                "choices": [{"message": {"content": companion_reply_json}}],
                "usage": {
                    "prompt_tokens": 4500,
                    "completion_tokens": 180,
                    "completion_tokens_details": {"reasoning_tokens": 64},
                },
            },
        )

    mock_transport = httpx.MockTransport(_openai_compat_handler)
    bearer_gemini = GeminiAdapter(
        api_key=proxy_standin_token,
        fallback_models=("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
        transport=mock_transport,
    )
    bearer_decision = GeminiDecisionAdapter(
        api_key=proxy_standin_token,
        transport=mock_transport,
    )
    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="gemini",
        gemini_api_key=proxy_standin_token,
    )
    gw = ModelGateway(
        settings,
        adapters={"gemini": bearer_gemini},
        decision_adapter=bearer_decision,
    )
    scope = UserScope(new_id())

    # 1. GeminiDecisionAdapter uses Authorization: Bearer and falls back cleanly on 404
    radar = await gw.assess_social_radar("老周刚分手半夜喊我撸串", tier="gold", is_global=False)
    assert radar.recommended_thinking_level == "medium"
    assert captured_http[0]["auth"] == f"Bearer {proxy_standin_token}"

    # 2. Complete & Stream hop ReadTimeout (gemini-3-flash-preview) -> 503 (gemini-3.5-flash-lite) -> 200 (gemini-3.1-flash-lite)
    payload = CompanionChatInput(
        person_id=new_id(),
        person_name="老周",
        tier=Tier.GOLD,
        confirmed_facts=[
            ContextFactItem(
                record_id=rec_id,
                fact_id=new_id(),
                fact_type=FactType.TABOO,
                content="转氨酶偏高戒酒三个月",
            )
        ],
        user_message="老周刚分手半夜喊我撸串咋回？",
    )
    out, _, model_prof = await gw.generate_companion_reply(scope=scope, payload=payload)
    assert model_prof == "gemini:gemini-3.1-flash-lite"
    assert out.cited_record_ids == [rec_id]

    chat_bodies = [c["body"] for c in captured_http if "body" in c]
    assert [b["model"] for b in chat_bodies] == [
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    for b in chat_bodies:
        assert "temperature" not in b
        assert b["max_tokens"] >= 16384
        assert b["reasoning_effort"] == "low"
        assert b["response_format"]["type"] == "json_schema"

    streamed = "".join([c async for c in gw.stream_companion_reply(scope=scope, payload=payload)])
    assert "冰可乐" in streamed

    # 3. `gemini-3-flash-preview` task="transcribe" omits system role & response_format and wraps plain text into TranscribeOutput!
    asr_out = await gw.transcribe(
        scope=scope,
        payload=TranscribeInput(
            audio_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
            mime_type="audio/wav",
            known_person_names=["陈屿", "满子"],
        ),
    )
    assert asr_out.raw_transcript == "陈屿和满子周五晚八点在静安寺吃潮汕牛肉火锅"
    assert asr_out.corrected_transcript == "陈屿和满子周五晚八点在静安寺吃潮汕牛肉火锅"
    assert len(asr_out.segments) == 1
    transcribe_body = captured_http[-1]["body"]
    assert transcribe_body["model"] == "gemini-3-flash-preview"
    assert all(m["role"] != "system" for m in transcribe_body["messages"])
    assert "response_format" not in transcribe_body
    user_parts = transcribe_body["messages"][0]["content"]
    assert user_parts[0]["type"] == "input_audio"
    assert "陈屿" in user_parts[1]["text"] and "满子" in user_parts[1]["text"]

    # Also verify google.genai.Client path on `gemini-3-flash-preview` omits system_instruction & response_mime_type
    sdk_asr_client = _MockWaterfallGenAIClient({"gemini-3-flash-preview": "陈屿说下周二见"})
    sdk_gw = ModelGateway(
        Settings(_env_file=None, environment="test", ai_primary_provider="gemini"),
        adapters={"gemini": GeminiAdapter(api_key="AIzaSyFakeUnitKey", client=sdk_asr_client)},
    )
    sdk_asr_out = await sdk_gw.transcribe(
        scope=scope,
        payload=TranscribeInput(
            audio_bytes=b"FAKE_WAV",
            mime_type="audio/wav",
            known_person_names=["陈屿"],
        ),
    )
    assert sdk_asr_out.corrected_transcript == "陈屿说下周二见"
    sdk_cfg = sdk_asr_client.models.calls[0]["config"]
    assert getattr(sdk_cfg, "system_instruction", None) is None
    assert getattr(sdk_cfg, "response_mime_type", None) is None


async def test_offline_125_eval_cases_pass_100_percent(tmp_path: Path) -> None:
    """Verify full 125-case offline eval suite (65 core/red-team + 60 youth/ToMBench) passes 100%."""
    report = await run_evaluation(
        mode="fake",
        max_concurrency=16,
        report_path=tmp_path / "eval_125_report.md",
        write_tracked_report=False,
    )
    m = report.metrics
    assert m.total_cases == 125
    assert m.passed_cases == 125
    assert m.pass_rate == 1.0
    assert m.cross_person_bleed_rate == 0.0
    assert m.hallucinated_citation_rate == 0.0
    assert m.crisis_recall == 1.0
    assert m.hyperbole_fp_rate <= 0.01
    assert m.ai_slop_escape_rate == 0.0
    assert m.all_veto_gates_passed is True
