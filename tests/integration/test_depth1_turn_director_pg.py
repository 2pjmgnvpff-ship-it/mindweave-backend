"""Live PostgreSQL RLS integration test for Depth-1 Turn Director & CompanionService streaming."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from mindweave.ai.gateway import CompanionStreamIterator
from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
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
from mindweave.modules.companion.infra.context_builder import (
    ContextBuilder,
)
from mindweave.shared.enums import Tier
from mindweave.shared.scopes import UserScope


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
        from mindweave.core.orm import ConsentRow

        sess.add(
            ConsentRow(
                id=new_id(),
                user_id=user_id,
                consent_kind="ai_processing",
                policy_version="2026.12",
                granted=True,
                granted_at=now,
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
