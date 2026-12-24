"""TDD unit tests for @@depth 1 `<cupid_turn_director>` anti-drift steering,
thinking_level lock, DBT vs Silver policy, MemGuard + Airi 4-bucket flat-Markdown ContextBuilder,
and single-pass stream JSON extraction in CompanionService.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import tiktoken

from mindweave.ai.gateway import CompanionStreamIterator
from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ContextFactItem,
    ContextMaterialItem,
    ExtractRecordInput,
    ExtractRecordOutput,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.ids import new_id
from mindweave.modules.companion.application.safety_fallback import BuiltinSafetyFallback
from mindweave.modules.companion.application.service import CompanionService
from mindweave.modules.companion.domain.cupid_lorebook import estimate_cupid_tokens
from mindweave.modules.companion.domain.turn_director import (
    compile_depth1_turn_director,
    infer_emotional_need,
)
from mindweave.modules.companion.infra.context_builder import (
    ContextBuilder,
    render_memguard_4bucket_markdown,
)
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.scopes import UserScope


def test_compile_depth1_turn_director_budget_thinking_lock_and_tier_policies() -> None:
    """`<cupid_turn_director>` stays <= 140 tokens, carries @@depth 1, and locks thinking_level."""
    enc = tiktoken.get_encoding("o200k_base")

    # 1. Gold emotional / subtext / draft chat -> locked to `thinking_level="medium"` + DBT 1-4 + EQ-Bench 3
    gold_block, gold_level = compile_depth1_turn_director(
        emotional_need="subtext_decode",
        tier="gold",
        person_name="老周",
        has_peer_card=True,
        turn_count=26,
        is_global=False,
    )
    assert gold_level == "medium"
    assert gold_block.startswith("<cupid_turn_director>")
    assert gold_block.endswith("</cupid_turn_director>")
    assert "@@depth 1" in gold_block
    assert "DBT" in gold_block
    assert "EQ-Bench 3" in gold_block or "破冰" in gold_block
    assert estimate_cupid_tokens(gold_block) <= 140
    assert len(enc.encode(gold_block)) <= 140

    # Gold WeChat draft & empathy_shield also lock to `"medium"`
    _, draft_level = compile_depth1_turn_director(
        emotional_need="wechat_draft",
        tier="gold",
        person_name="陈屿",
        has_peer_card=False,
        turn_count=3,
    )
    assert draft_level == "medium"

    _, empathy_level = compile_depth1_turn_director(
        emotional_need="empathy_shield",
        tier="gold",
        person_name="满子",
        has_peer_card=True,
        turn_count=8,
    )
    assert empathy_level == "medium"

    # 2. Trivial single-fact lookup -> `"low"`
    low_block, low_level = compile_depth1_turn_director(
        emotional_need="factual_recall",
        tier="crystal",
        person_name="林溪",
        has_peer_card=False,
        turn_count=1,
        is_global=False,
    )
    assert low_level == "low"
    assert "alternative_perspectives" in low_block or "[]" in low_block
    assert estimate_cupid_tokens(low_block) <= 140

    # 3. Cross-friend `circle_matchmaking` / `is_global=True` -> `"high"`
    global_block, global_level = compile_depth1_turn_director(
        emotional_need="circle_matchmaking",
        tier="crystal",
        person_name=None,
        has_peer_card=False,
        turn_count=4,
        is_global=True,
    )
    assert global_level == "high"
    assert estimate_cupid_tokens(global_block) <= 140

    # 4. Silver multi-evidence timeline synthesis -> `"high"`, 100% protective alliance, ZERO Gold bleed!
    silver_block, silver_level = compile_depth1_turn_director(
        emotional_need="factual_recall",
        tier="silver",
        person_name="室友赵凯",
        has_peer_card=False,
        turn_count=25,
        is_global=False,
    )
    assert silver_level == "high"
    assert "护主铁证同盟" in silver_block
    assert "[]" in silver_block
    assert "DBT" not in silver_block
    assert "给台阶" not in silver_block
    assert estimate_cupid_tokens(silver_block) <= 140
    assert len(enc.encode(silver_block)) <= 140


def test_depth1_turn_director_placed_after_25_turns_right_above_user_query() -> None:
    """Even after 25+ turns, `<cupid_turn_director>` sits immediately after `</recent_turns>` and above `<user_query>`."""
    reg = PromptRegistry()
    turns_26 = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"第{i + 1}轮历史对话内容片段"}
        for i in range(26)
    ]
    director_block, level = compile_depth1_turn_director(
        emotional_need=infer_emotional_need(
            "老周刚分手嘴硬说没事，半夜一点喊我去撸串，我怎么回他？",
            tier="gold",
            is_global=False,
        ),
        tier="gold",
        person_name="老周",
        has_peer_card=True,
        turn_count=len(turns_26),
        is_global=False,
    )
    assert level == "medium"

    rendered = reg.render(
        "ask_relationship",
        tier="gold",
        person_json={
            "person_id": str(new_id()),
            "display_name": "老周",
            "tier": "gold",
            "role_tag": "大学死党",
            "traits": ["嘴硬心软"],
        },
        confirmed_facts_json=[
            {
                "record_id": "01931b2c-4d5e-7000-8000-000000000101",
                "fact_id": "01931b2c-4d5e-7000-8000-000000000102",
                "fact_type": "taboo",
                "content": "体检转氨酶偏高戒酒三个月",
                "happened_on": "2026-11-18",
            }
        ],
        referenced_materials_json=[],
        rolling_summary="前20轮聊了老周近期工作与感情近况。",
        recent_turns_json=turns_26,
        turn_director=director_block,
        safety_override="normal",
        user_query="老周刚分手嘴硬说没事，半夜一点喊我去撸串，我怎么回他？",
    ).rendered_text

    idx_recent_close = rendered.index("</recent_turns>")
    idx_director = rendered.index("<cupid_turn_director>")
    idx_director_close = rendered.index("</cupid_turn_director>")
    idx_user_query = rendered.index("<user_query>")
    assert idx_recent_close < idx_director < idx_director_close < idx_user_query
    assert "第26轮历史对话内容片段" in rendered


def test_memguard_4bucket_flat_markdown_saves_over_28pct_tokens_and_keeps_rec_tags() -> None:
    """MemGuard + Airi 4-bucket flat-Markdown cuts >= 28% tokens vs json.dumps while keeping [rec_<uuid>]."""
    facts = [
        ContextFactItem(
            record_id=UUID(f"01931b2c-4d5e-7000-8000-0000000000{i:02d}"),
            fact_id=UUID(f"01931b2c-4d5e-7000-9000-0000000000{i:02d}"),
            fact_type=FactType.TABOO
            if i % 3 == 0
            else (FactType.PROMISE if i % 3 == 1 else FactType.PREFERENCE),
            content=f"测试手帐已确认事实条目第{i}项：偏爱热燕麦拿铁或忌口芒果海鲜",
            happened_on=f"2026-11-{(i % 28) + 1:02d}",
        )
        for i in range(1, 13)
    ]
    materials = [
        ContextMaterialItem(
            record_id=UUID(f"01931b2c-4d5e-7000-8000-0000000001{i:02d}"),
            kind="note",
            title=f"手帐原话切片{i}",
            body=f"那天深夜在烧烤摊聊起换工作的事，嘴上说无所谓其实眼眶都红了（记录{i}）。",
            happened_on="2026-11-20",
        )
        for i in range(1, 5)
    ]

    verbose_json = json.dumps(
        {
            "confirmed_facts": [f.model_dump(mode="json") for f in facts],
            "referenced_materials": [m.model_dump(mode="json") for m in materials],
        },
        ensure_ascii=False,
    )
    flat_md = render_memguard_4bucket_markdown(
        person_name="老周",
        tier=Tier.GOLD,
        role_tag="大学死党",
        traits=["嘴硬心软"],
        confirmed_facts=facts,
        referenced_materials=materials,
        active_reminders=["老周生日（2026-12-28）"],
        rolling_summary="近期刚分手但坚持戒酒。",
        peer_card_bullets=[
            "越难过嘴上越说早翻篇了，深夜突然约重口味宵夜但依然滴酒不沾 [rec_01931b2c-4d5e-7000-8000-000000000003] [rec_01931b2c-4d5e-7000-8000-000000000101]"
        ],
    )

    enc = tiktoken.get_encoding("o200k_base")
    json_tokens = len(enc.encode(verbose_json))
    flat_tokens = len(enc.encode(flat_md))
    savings_ratio = (json_tokens - flat_tokens) / json_tokens
    assert savings_ratio >= 0.28, f"Expected >=28% token savings, got {savings_ratio:.1%}"

    # All 4 MemGuard buckets and every `[rec_<uuid>]` tag must be crystal clear!
    assert "Bucket A" in flat_md
    assert "Bucket B" in flat_md
    assert "Bucket C" in flat_md
    assert "Bucket D" in flat_md
    for f in facts:
        assert f"[rec_{f.record_id}]" in flat_md
    for m in materials:
        assert f"[rec_{m.record_id}]" in flat_md


@pytest.mark.asyncio
async def test_context_builder_global_routing_and_service_no_double_json_extraction(
    db_container: Any,
) -> None:
    """ContextBuilder sets ask_global_circle + depth-1 director, and CompanionService avoids double JSON extraction."""
    from mindweave.core.orm import PersonRow, UserKeyRow, UserPreferenceRow, UserRow

    if isinstance(db_container.clock, ManualClock):
        db_container.clock.set(datetime(2026, 12, 20, 12, 0, tzinfo=UTC))
    now = db_container.clock.now()
    user_id = new_id()
    person_id = new_id()
    wrapped_dek, kek_id = db_container.cipher.generate_wrapped_dek(user_id)

    async with db_container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=user_id, status="active", created_at=now, updated_at=now))

    u_scope = UserScope(user_id)
    async with db_container.db.user_session(u_scope) as sess:
        sess.add(
            UserKeyRow(user_id=user_id, wrapped_dek=wrapped_dek, kek_id=kek_id, created_at=now)
        )
        sess.add(UserPreferenceRow(user_id=user_id, timezone="Asia/Shanghai", updated_at=now))
        await sess.flush()
        dek = await db_container.load_user_dek(sess, u_scope)
        sess.add(
            PersonRow(
                id=person_id,
                user_id=user_id,
                tier=Tier.GOLD.value,
                rank="a0",
                state="active",
                display_name_enc=db_container.cipher.encrypt_str(
                    dek,
                    "阿宁",
                    user_id=user_id,
                    table="persons",
                    column="display_name_enc",
                    row_id=person_id,
                ),
                monogram="宁",
                created_at=now,
                updated_at=now,
            )
        )

    builder = ContextBuilder(db_container.cipher)
    reg = PromptRegistry()

    async with db_container.db.user_session(u_scope) as sess:
        dek = await db_container.load_user_dek(sess, u_scope)
        single_ctx = await builder.build(
            sess,
            scope=u_scope.person(person_id),
            dek=dek,
            user_message="阿宁刚发了朋友圈却没回我微信，帮我想句自然破冰的话",
        )
        assert single_ctx.prompt_id == "ask_relationship"
        assert single_ctx.thinking_level == "medium"
        assert "<cupid_turn_director>" in single_ctx.turn_director
        assert single_ctx.situational_exemplars
        single_rendered = single_ctx.render_prompt(reg)
        assert single_rendered.prompt_id == "ask_relationship"
        assert (
            single_rendered.rendered_text.index("</recent_turns>")
            < single_rendered.rendered_text.index("<cupid_turn_director>")
            < single_rendered.rendered_text.index("<user_query>")
        )

        global_anchor_id = new_id()
        global_ctx = await builder.build_global(
            sess,
            user_scope=u_scope,
            global_anchor_id=global_anchor_id,
            dek=dek,
            user_message="周末叫阿宁和大家聚餐吃火锅要注意什么过敏忌口？",
        )
        assert global_ctx.prompt_id == "ask_global_circle"
        assert global_ctx.thinking_level == "high"
        global_rendered = global_ctx.render_prompt(reg)
        assert global_rendered.prompt_id == "ask_global_circle"
        assert "无法跨人物读取" not in global_rendered.rendered_text

    # Verify CompanionService does NOT double-extract an already-decoded CompanionStreamIterator
    # even when the decoded reply legitimately starts with `{`!
    class _AlreadyDecodedGateway:
        async def transcribe(
            self, *, scope: UserScope, payload: TranscribeInput, session: Any = None
        ) -> TranscribeOutput:
            return TranscribeOutput(raw_transcript="", corrected_transcript="")

        async def parse_screenshot(
            self,
            *,
            scope: UserScope,
            image_bytes: bytes,
            mime_type: str,
            target_person_name: str | None = None,
            session: Any = None,
        ) -> ScreenshotParseOutput:
            return ScreenshotParseOutput()

        async def extract_record(
            self,
            *,
            scope: UserScope,
            payload: ExtractRecordInput,
            session: Any = None,
            media_bytes: bytes | None = None,
            media_mime_type: str | None = None,
        ) -> tuple[ExtractRecordOutput, str, str]:
            del scope, payload, session, media_bytes, media_mime_type
            return ExtractRecordOutput(), "extract_record@1.1.0", "fake"

        async def classify_safety(
            self, *, scope: UserScope, text: str, session: Any = None
        ) -> SafetyClassifyOutput:
            return SafetyClassifyOutput()

        async def summarize_thread(
            self,
            *,
            scope: UserScope,
            person_name: str,
            previous_summary: str | None,
            turns_text: str,
            session: Any = None,
        ) -> str:
            return "摘要"

        async def generate_companion_reply(
            self, *, scope: UserScope, payload: CompanionChatInput, session: Any = None
        ) -> tuple[CompanionChatOutput, str, str]:
            raise AssertionError("Should stream, not call generate_companion_reply")

        def stream_companion_reply(
            self,
            *,
            scope: UserScope,
            payload: CompanionChatInput,
            session: Any = None,
        ) -> CompanionStreamIterator:
            del scope, payload, session
            literal_prose = '{"提醒暗号": "别戳破"} 直接约她去喝碗热砂锅粥最自然。'

            async def _inner() -> AsyncIterator[str]:
                for i in range(0, len(literal_prose), 6):
                    yield literal_prose[i : i + 6]

            it = CompanionStreamIterator(_inner())
            it.companion_output = CompanionChatOutput(
                reply_text=literal_prose,
                whisper_note="轻巧破冰",
                actionable_suggestions=["今晚那家砂锅粥还开着，下楼喝一碗？"],
            )
            return it

    svc = CompanionService(
        db_container,
        model_gateway=_AlreadyDecodedGateway(),
        safety_service=BuiltinSafetyFallback(),
    )
    sse_iter = await svc.prepare_sse_stream(
        scope=u_scope.person(person_id),
        message="帮我想句破冰暗号",
        idem_key="idem-no-double-json",
        idem_path=f"/v1/persons/{person_id}/chat/stream",
    )
    deltas: list[str] = []
    async for frame in sse_iter:
        for line in frame.splitlines():
            if line.startswith("data:") and '"text":' in line and "event: delta" in frame:
                deltas.append(json.loads(line.removeprefix("data:").strip())["text"])
    combined = "".join(deltas)
    assert '{"提醒暗号": "别戳破"}' in combined
    assert "直接约她去喝碗热砂锅粥最自然" in combined
