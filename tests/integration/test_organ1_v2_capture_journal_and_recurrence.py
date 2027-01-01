"""Organ-1 v2 downstream integration tests: `CaptureService`, `reminders_helper`,
`MemoryService` (`InboxItemDto`), and `companion/writeback.py` zero-regex contracts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import mindweave.modules.capture.application.service as capture_service_mod
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordInput,
    ExtractRecordOutput,
    SafetyClassifyOutput,
    SafetyDecision,
    ScreenshotParseOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.crypto import normalize_alias_for_index
from mindweave.core.dependencies import AppContainer
from mindweave.core.errors import register_exception_handlers
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    ChatMessageRow,
    ChatThreadRow,
    ConsentRow,
    PersonAliasRow,
    PersonRow,
    RecordRow,
    ReminderRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.modules.capture.api import router as capture_router
from mindweave.modules.companion.application.writeback import writeback_facts_from_chat_message
from mindweave.modules.memory.api import router as memory_router
from mindweave.modules.memory.infra.repository import (
    create_person_with_primary_alias,
    decrypt_person_role_tag,
    decrypt_record_fields,
)
from mindweave.shared.enums import (
    FactType,
    PersonState,
    Polarity,
    ReminderRule,
    SafetyCategory,
    Tier,
)
from mindweave.shared.scopes import PersonScope, UserScope


@dataclass
class ProgrammableV2Gateway:
    """Deterministic `ModelGatewayPort` returning exact `ExtractRecordOutput v2` payloads."""

    extract_handler: Callable[[UserScope, ExtractRecordInput], ExtractRecordOutput]
    extract_calls: list[ExtractRecordInput] = field(default_factory=list)

    async def transcribe(
        self,
        *,
        scope: UserScope,
        payload: TranscribeInput,
        session: AsyncSession | None = None,
    ) -> TranscribeOutput:
        del scope, session
        return TranscribeOutput(
            raw_transcript="",
            corrected_transcript="",
            duration_ms=5000,
        )

    async def parse_screenshot(
        self,
        *,
        scope: UserScope,
        image_bytes: bytes,
        mime_type: str,
        target_person_name: str | None = None,
        session: AsyncSession | None = None,
    ) -> ScreenshotParseOutput:
        del scope, image_bytes, mime_type, target_person_name, session
        return ScreenshotParseOutput()

    async def extract_record(
        self,
        *,
        scope: UserScope,
        payload: ExtractRecordInput,
        session: AsyncSession | None = None,
        media_bytes: bytes | None = None,
        media_mime_type: str | None = None,
    ) -> tuple[ExtractRecordOutput, str, str]:
        del session, media_bytes, media_mime_type
        self.extract_calls.append(payload)
        return (
            self.extract_handler(scope, payload),
            "extract_record@2.0.0",
            "gemini-3-flash-preview",
        )

    async def generate_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: AsyncSession | None = None,
    ) -> tuple[CompanionChatOutput, str, str]:
        del scope, payload, session
        raise NotImplementedError

    async def stream_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: AsyncSession | None = None,
    ) -> AsyncIterator[str]:
        del scope, payload, session
        if False:
            yield ""

    async def classify_safety(
        self,
        *,
        scope: UserScope,
        text: str,
        session: AsyncSession | None = None,
    ) -> SafetyClassifyOutput:
        del scope, text, session
        return SafetyClassifyOutput(category=SafetyCategory.NORMAL)

    async def summarize_thread(
        self,
        *,
        scope: UserScope,
        person_name: str,
        previous_summary: str | None,
        turns_text: str,
        session: AsyncSession | None = None,
    ) -> str:
        del scope, person_name, previous_summary, turns_text, session
        return ""


@dataclass
class NormalSafetyService:
    async def evaluate(
        self,
        *,
        scope: UserScope,
        text: str,
        session: AsyncSession | None = None,
    ) -> SafetyDecision:
        del scope, text, session
        return SafetyDecision(category=SafetyCategory.NORMAL)


async def _provision_user(
    container: AppContainer,
    *,
    timezone: str = "Asia/Shanghai",
) -> tuple[UserScope, str, bytes]:
    if isinstance(container.clock, ManualClock):
        container.clock.set(datetime(2027, 1, 1, 4, 0, 0, tzinfo=UTC))

    user_id = new_id()
    async with container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=user_id, status="active"))

    scope = UserScope(user_id=user_id)
    wrapped_dek, kek_id = container.cipher.generate_wrapped_dek(user_id)
    async with container.db.user_session(scope) as sess:
        sess.add(UserKeyRow(user_id=user_id, wrapped_dek=wrapped_dek, kek_id=kek_id))
        sess.add(
            ConsentRow(
                id=new_id(),
                user_id=user_id,
                consent_kind="ai_processing",
                policy_version="2026.12",
                granted=True,
                granted_at=container.clock.now(),
            )
        )
        sess.add(UserPreferenceRow(user_id=user_id, timezone=timezone))
        await sess.flush()
        dek = await container.load_user_dek(sess, scope)

    token, _ = container.tokens.create_access_token(user_id, now=container.clock.now())
    return scope, token, dek


async def _seed_person(
    container: AppContainer,
    scope: UserScope,
    dek: bytes,
    *,
    display_name: str,
    tier: Tier = Tier.CRYSTAL,
    aliases: tuple[str, ...] = (),
) -> UUID:
    now = container.clock.now()
    async with container.db.user_session(scope) as sess:
        person = await create_person_with_primary_alias(
            sess,
            scope=scope,
            dek=dek,
            cipher=container.cipher,
            display_name=display_name,
            tier=tier,
            state=PersonState.ACTIVE,
            now=now,
        )
        for extra_alias in aliases:
            aid = new_id()
            sess.add(
                PersonAliasRow(
                    id=aid,
                    user_id=scope.user_id,
                    person_id=person.id,
                    alias_enc=container.cipher.encrypt_str(
                        dek,
                        extra_alias,
                        user_id=scope.user_id,
                        table="person_aliases",
                        column="alias_enc",
                        row_id=aid,
                    ),
                    alias_hmac=container.cipher.compute_blind_index(
                        dek,
                        user_id=scope.user_id,
                        domain="alias",
                        normalized_value=normalize_alias_for_index(extra_alias),
                    ),
                    kind="nickname",
                    is_primary=False,
                    created_at=now,
                )
            )
        return person.id


def _build_app(container: AppContainer, gateway: ProgrammableV2Gateway) -> FastAPI:
    app = FastAPI()
    app.state.container = container
    container.extras["gateway"] = gateway
    container.extras["safety"] = NormalSafetyService()
    register_exception_handlers(app)
    app.include_router(capture_router, prefix="/v1")
    app.include_router(memory_router, prefix="/v1")
    return app


def _auth(token: str, idem: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return headers


@pytest.mark.asyncio
async def test_cross_person_birthday_prep_creates_zero_yearly_reminder_on_coactor(
    db_container: AppContainer,
) -> None:
    """Multi-person capture: `陈默` discussing `阿哲`'s birthday on 2027-01-15 with
    `reminder_recurrence="once"` MUST NEVER get `ReminderRule.YEARLY` (neither at capture
    nor after Inbox confirmation), while `阿哲` gets `ReminderRule.YEARLY`, and both get
    distinct warm `RecordRow.body_enc` from `person_journals`."""
    scope, token, dek = await _provision_user(db_container)
    chenmo_id = await _seed_person(db_container, scope, dek, display_name="陈默", tier=Tier.CRYSTAL)
    azhe_id = await _seed_person(db_container, scope, dek, display_name="阿哲", tier=Tier.CRYSTAL)

    chenmo_journal_body = "今天刚跟陈默通了电话，商量一月十五号凑钱买坂本龙一首版黑胶，聚会那天他还会自带刚烘好的瑰夏手冲咖啡豆。"
    azhe_journal_body = (
        "一月十五号是阿哲的生日，我和陈默准备挑一张坂本龙一的首版黑胶作为惊喜送给他。"
    )

    def _extract(_scope: UserScope, _inp: ExtractRecordInput) -> ExtractRecordOutput:
        return ExtractRecordOutput(
            persons=[
                ExtractedPersonCandidate(
                    mention="陈默",
                    matched_person_id=chenmo_id,
                    confidence=0.98,
                ),
                ExtractedPersonCandidate(
                    mention="阿哲",
                    matched_person_id=azhe_id,
                    confidence=0.98,
                ),
            ],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="陈默",
                    person_id=chenmo_id,
                    card_title="与陈默筹备黑胶礼物",
                    journal_body=chenmo_journal_body,
                ),
                ExtractedPersonJournal(
                    person_mention="阿哲",
                    person_id=azhe_id,
                    card_title="阿哲一月十五庆生",
                    journal_body=azhe_journal_body,
                ),
            ],
            facts=[
                # Worst-case stress test: even if fact_type is DATE and content mentions "给阿哲过生日",
                # explicit reminder_recurrence="once" MUST prevent any YEARLY rule on 陈默!
                ExtractedFactItem(
                    person_mention="陈默",
                    person_id=chenmo_id,
                    fact_type=FactType.DATE,
                    polarity=Polarity.POSITIVE,
                    title="凑钱筹备黑胶礼物",
                    content="1月15日和陈默一起给阿哲过生日凑钱买坂本龙一首版黑胶",
                    trigger_date="2027-01-15",
                    should_remind=True,
                    reminder_recurrence="once",
                    confidence=0.96,
                ),
                ExtractedFactItem(
                    person_mention="阿哲",
                    person_id=azhe_id,
                    fact_type=FactType.DATE,
                    polarity=Polarity.POSITIVE,
                    title="公历生日",
                    content="阿哲公历1月15日过生日",
                    trigger_date="2027-01-15",
                    should_remind=True,
                    reminder_recurrence="yearly",
                    confidence=0.97,
                ),
            ],
        )

    gateway = ProgrammableV2Gateway(extract_handler=_extract)
    app = _build_app(db_container, gateway)

    raw_narrative = (
        "刚跟陈默通了个电话，商量一月十五号给阿哲过生日凑钱买礼物的事，"
        "准备买张坂本龙一的首版黑胶，陈默说聚会那天他自带刚烘好的瑰夏手冲咖啡豆。"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cap_resp = await client.post(
            "/v1/captures?sync=true",
            headers=_auth(token, idem="organ1-v2-cross-bday-1"),
            json={"source": "text", "routeMode": "global", "text": raw_narrative},
        )
        assert cap_resp.status_code == 201, cap_resp.text
        cap_json = cap_resp.json()
        splits_by_name = {s["personName"]: s for s in cap_json["splits"]}
        assert splits_by_name["陈默"]["body"] == chenmo_journal_body
        assert splits_by_name["阿哲"]["body"] == azhe_journal_body
        assert "与陈默筹备黑胶礼物" in splits_by_name["陈默"]["tag"]
        assert "阿哲一月十五庆生" in splits_by_name["阿哲"]["tag"]

        # Confirm any pending inbox items to prove resolve_inbox_item ALSO preserves recurrence!
        inbox_resp = await client.get("/v1/inbox?status=open", headers=_auth(token))
        assert inbox_resp.status_code == 200
        for idx, it in enumerate(inbox_resp.json()["items"]):
            res_resp = await client.post(
                f"/v1/inbox/{it['id']}:resolve",
                headers=_auth(token, idem=f"organ1-v2-cross-bday-res-{idx}"),
                json={"action": "confirm", "targetPersonId": it["personId"]},
            )
            assert res_resp.status_code == 200, res_resp.text

    async with db_container.db.user_session(scope) as sess:
        chenmo_rems = list(
            (
                await sess.scalars(select(ReminderRow).where(ReminderRow.person_id == chenmo_id))
            ).all()
        )
        azhe_rems = list(
            (await sess.scalars(select(ReminderRow).where(ReminderRow.person_id == azhe_id))).all()
        )
        assert all(r.rule != ReminderRule.YEARLY.value for r in chenmo_rems)
        assert [r.rule for r in chenmo_rems] == [ReminderRule.ONCE.value]
        assert [r.rule for r in azhe_rems] == [ReminderRule.YEARLY.value]

        chenmo_rec = await sess.scalar(select(RecordRow).where(RecordRow.person_id == chenmo_id))
        azhe_rec = await sess.scalar(select(RecordRow).where(RecordRow.person_id == azhe_id))
        assert chenmo_rec is not None and azhe_rec is not None
        _, chenmo_body, _ = decrypt_record_fields(db_container.cipher, dek, chenmo_rec)
        _, azhe_body, _ = decrypt_record_fields(db_container.cipher, dek, azhe_rec)
        assert chenmo_body == chenmo_journal_body
        assert azhe_body == azhe_journal_body

    # Also verify zero co-actor wall-patch regex exists on CaptureService module
    assert not hasattr(capture_service_mod, "_CO_ACTOR_MENTION_RE")


@pytest.mark.asyncio
async def test_capture_respects_explicit_should_remind_false_even_with_trigger_date(
    db_container: AppContainer,
) -> None:
    """Historical or already-completed dated stories with explicit `should_remind=False`
    MUST spawn `0` `ReminderRow`s across both `CaptureService` and `companion/writeback.py`."""
    scope, token, dek = await _provision_user(db_container)
    xiaolu_id = await _seed_person(db_container, scope, dek, display_name="小鹿", tier=Tier.CRYSTAL)

    def _extract(_scope: UserScope, _inp: ExtractRecordInput) -> ExtractRecordOutput:
        return ExtractRecordOutput(
            persons=[
                ExtractedPersonCandidate(
                    mention="小鹿",
                    matched_person_id=xiaolu_id,
                    confidence=0.98,
                )
            ],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="小鹿",
                    person_id=xiaolu_id,
                    card_title="跨年夜与小鹿吃火锅",
                    journal_body="昨天十二月三十一号和小鹿去吃了潮汕牛肉火锅，顺便给她补过了生日。",
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="小鹿",
                    person_id=xiaolu_id,
                    fact_type=FactType.DATE,
                    polarity=Polarity.POSITIVE,
                    title="补过生日聚餐",
                    content="2026-12-31 陪小鹿补过了生日吃了火锅",
                    trigger_date="2026-12-31",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.95,
                ),
                ExtractedFactItem(
                    person_mention="小鹿",
                    person_id=xiaolu_id,
                    fact_type=FactType.PROMISE,
                    polarity=Polarity.POSITIVE,
                    title="已兑现借书约定",
                    content="2027-01-10 前借给小鹿的画册今天已经当面给她了",
                    trigger_date="2027-01-10",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.95,
                ),
            ],
        )

    gateway = ProgrammableV2Gateway(extract_handler=_extract)
    app = _build_app(db_container, gateway)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cap_resp = await client.post(
            "/v1/captures?sync=true",
            headers=_auth(token, idem="organ1-v2-no-remind-1"),
            json={
                "source": "text",
                "routeMode": "current",
                "activePersonId": str(xiaolu_id),
                "text": "昨天十二月三十一号和小鹿去吃了火锅补过了生日，答应一月十号前借她的画册也当面给她了。",
            },
        )
        assert cap_resp.status_code == 201, cap_resp.text

        inbox_resp = await client.get("/v1/inbox?status=open", headers=_auth(token))
        assert inbox_resp.status_code == 200
        for idx, it in enumerate(inbox_resp.json()["items"]):
            res_resp = await client.post(
                f"/v1/inbox/{it['id']}:resolve",
                headers=_auth(token, idem=f"organ1-v2-no-remind-res-{idx}"),
                json={"action": "confirm", "targetPersonId": str(xiaolu_id)},
            )
            assert res_resp.status_code == 200, res_resp.text

    # Also test companion chat writeback with explicit should_remind=False
    msg_id = new_id()
    thread_id = new_id()
    chat_text = "顺便帮我记一下：上个月十二月二十号和小鹿一起去看了坂本龙一纪念展"
    async with db_container.db.user_session(scope) as sess:
        now = db_container.clock.now()
        sess.add(
            ChatThreadRow(
                id=thread_id,
                user_id=scope.user_id,
                person_id=xiaolu_id,
                message_count=1,
                created_at=now,
                updated_at=now,
            )
        )
        await sess.flush()
        sess.add(
            ChatMessageRow(
                id=msg_id,
                user_id=scope.user_id,
                thread_id=thread_id,
                person_id=xiaolu_id,
                role="user",
                content_enc=db_container.cipher.encrypt_str(
                    dek,
                    chat_text,
                    user_id=scope.user_id,
                    table="chat_messages",
                    column="content_enc",
                    row_id=msg_id,
                ),
                tier_snapshot=Tier.CRYSTAL.value,
                safety_category=SafetyCategory.NORMAL.value,
                has_unrecorded_gap=False,
            )
        )

    wb_gateway = ProgrammableV2Gateway(
        extract_handler=lambda _s, _p: ExtractRecordOutput(
            persons=[
                ExtractedPersonCandidate(
                    mention="小鹿",
                    matched_person_id=xiaolu_id,
                    confidence=0.97,
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="小鹿",
                    person_id=xiaolu_id,
                    fact_type=FactType.DATE,
                    polarity=Polarity.POSITIVE,
                    title="看纪念展",
                    content="2026-12-20 和小鹿看了纪念展",
                    trigger_date="2026-12-20",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.96,
                )
            ],
        )
    )
    wb_res = await writeback_facts_from_chat_message(
        db_container,
        scope=PersonScope(user_id=scope.user_id, person_id=xiaolu_id),
        message_id=msg_id,
        model_gateway=wb_gateway,
    )
    assert wb_res.status in ("completed", "needs_review")

    async with db_container.db.user_session(scope) as sess:
        all_rems = list(
            (
                await sess.scalars(select(ReminderRow).where(ReminderRow.user_id == scope.user_id))
            ).all()
        )
        assert all_rems == []


@pytest.mark.asyncio
async def test_cold_start_suggested_silver_tier_roundtrip_and_inbox_dto(
    db_container: AppContainer,
) -> None:
    """0-friend cold-start: `ExtractedPersonCandidate(suggested_tier=Tier.SILVER,
    suggested_role_tag="部门总监")` populates `InboxItemDto.suggested_tier` &
    `InboxItemDto.suggested_role_tag`, and `resolve_inbox_item(action="create_person")`
    persists `tier="silver"` (`银箭`) and encrypted `role_tag_enc`."""
    scope, token, dek = await _provision_user(db_container)

    silver_journal = "周五临近下班周总监口头要求推翻既定排期并周末无偿重做，我已发正式邮件抄送项目组确认变更范围留痕。"

    def _extract(_scope: UserScope, _inp: ExtractRecordInput) -> ExtractRecordOutput:
        return ExtractRecordOutput(
            suggest_new_persons=["周总监"],
            persons=[
                ExtractedPersonCandidate(
                    mention="周总监",
                    is_new_person=True,
                    suggested_tier=Tier.SILVER,
                    suggested_role_tag="部门总监",
                    confidence=0.97,
                )
            ],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="周总监",
                    card_title="周五排期变更邮件留痕",
                    journal_body=silver_journal,
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="周总监",
                    fact_type=FactType.EVENT,
                    polarity=Polarity.NEGATIVE,
                    title="口头推翻排期与邮件留痕",
                    content="周五下班前口头要求推翻既定排期，我已发正式邮件抄送项目组确认范围。",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.95,
                )
            ],
        )

    gateway = ProgrammableV2Gateway(extract_handler=_extract)
    app = _build_app(db_container, gateway)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cap_resp = await client.post(
            "/v1/captures?sync=true",
            headers=_auth(token, idem="organ1-v2-cold-silver-1"),
            json={
                "source": "text",
                "routeMode": "global",
                "text": silver_journal,
            },
        )
        assert cap_resp.status_code == 201, cap_resp.text

        inbox_resp = await client.get("/v1/inbox?status=open", headers=_auth(token))
        assert inbox_resp.status_code == 200, inbox_resp.text
        items = inbox_resp.json()["items"]
        new_person_items = [it for it in items if it["kind"] == "new_person_confirm"]
        assert len(new_person_items) == 1
        silver_item = new_person_items[0]
        assert silver_item["mention"] == "周总监"
        assert silver_item["suggestedTier"] == Tier.SILVER.value
        assert silver_item["suggestedRoleTag"] == "部门总监"
        assert "\u94f6\u76fe" not in inbox_resp.text

        # Resolve with create_person WITHOUT repeating tier/roleTag in body to verify payload fallback,
        # which also matches explicit `{tier: it.suggestedTier, roleTag: it.suggestedRoleTag}`!
        resolve_resp = await client.post(
            f"/v1/inbox/{silver_item['id']}:resolve",
            headers=_auth(token, idem="organ1-v2-cold-silver-resolve-1"),
            json={
                "action": "create_person",
                "displayName": "周总监",
            },
        )
        assert resolve_resp.status_code == 200, resolve_resp.text
        resolved_json = resolve_resp.json()
        target_pid = UUID(resolved_json["targetPersonId"])

    async with db_container.db.user_session(scope) as sess:
        p_row = await sess.get(PersonRow, target_pid)
        assert p_row is not None
        assert p_row.state == PersonState.ACTIVE.value
        assert p_row.tier == Tier.SILVER.value
        assert p_row.role_tag_enc is not None
        assert decrypt_person_role_tag(db_container.cipher, dek, p_row) == "部门总监"

        rec_row = await sess.scalar(select(RecordRow).where(RecordRow.person_id == target_pid))
        assert rec_row is not None
        rec_title, rec_body, _ = decrypt_record_fields(db_container.cipher, dek, rec_row)
        assert rec_body == silver_journal
        assert "周五排期变更邮件留痕" in rec_title


@pytest.mark.asyncio
async def test_explicit_recurrence_helper_bystander_exclusion_and_role_tag_override(
    db_container: AppContainer,
) -> None:
    """Verify:
    1) Bystander phrase (`刚跟快递师傅通了个电话商量放驿站`) is NEVER regex-scraped into a phantom person;
    2) Explicit `roleTag` & `tier` on `InboxResolveRequest` (`POST /v1/inbox/{id}:resolve`) persist cleanly;
    3) `upsert_reminder_for_fact` handles `explicit_recurrence` (`"none"`, `"once"`, `"yearly"`, `None`)."""
    from datetime import date

    from mindweave.core.orm import FactRow
    from mindweave.modules.memory.infra.reminders_helper import upsert_reminder_for_fact
    from mindweave.modules.memory.infra.repository import decrypt_person_display_name
    from mindweave.shared.enums import (
        UNASSIGNED_PERSON_SLUG,
        CreatedBy,
        FactStatus,
        ReminderStatus,
        SourceSpeaker,
        TimeStatus,
    )

    scope, token, dek = await _provision_user(db_container)

    def _extract(_scope: UserScope, _inp: ExtractRecordInput) -> ExtractRecordOutput:
        return ExtractRecordOutput(
            suggest_new_persons=["林总监"],
            persons=[
                ExtractedPersonCandidate(
                    mention="林总监",
                    is_new_person=True,
                    suggested_tier=Tier.SILVER,
                    suggested_role_tag="部门主管",
                    confidence=0.96,
                )
            ],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="林总监",
                    card_title="项目范围书面确认",
                    journal_body="今天对林总监临时口头加塞的需求发了正式确认邮件留痕。",
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="林总监",
                    fact_type=FactType.NOTE,
                    polarity=Polarity.NEUTRAL,
                    title="需求确认邮件",
                    content="对口头加塞的需求已发正式确认邮件留痕",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.95,
                )
            ],
        )

    gateway = ProgrammableV2Gateway(extract_handler=_extract)
    app = _build_app(db_container, gateway)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cap_resp = await client.post(
            "/v1/captures?sync=true",
            headers=_auth(token, idem="organ1-v2-bystander-1"),
            json={
                "source": "text",
                "routeMode": "global",
                "text": "刚跟快递师傅通了个电话商量放驿站的事，顺便记一下今天对林总监口头加塞需求发了确认邮件留痕。",
            },
        )
        assert cap_resp.status_code == 201, cap_resp.text
        inbox_items = (await client.get("/v1/inbox?status=open", headers=_auth(token))).json()[
            "items"
        ]
        assert len(inbox_items) == 1
        assert inbox_items[0]["mention"] == "林总监"

        res_resp = await client.post(
            f"/v1/inbox/{inbox_items[0]['id']}:resolve",
            headers=_auth(token, idem="organ1-v2-bystander-res-1"),
            json={
                "action": "create_person",
                "displayName": "林总监",
                "tier": "silver",
                "roleTag": "产品研发总监",
            },
        )
        assert res_resp.status_code == 200, res_resp.text
        lin_pid = UUID(res_resp.json()["targetPersonId"])

    async with db_container.db.user_session(scope) as sess:
        person_rows = list(
            (
                await sess.scalars(
                    select(PersonRow).where(
                        PersonRow.user_id == scope.user_id,
                        PersonRow.deleted_at.is_(None),
                        PersonRow.slug.is_distinct_from(UNASSIGNED_PERSON_SLUG),
                    )
                )
            ).all()
        )
        names = [decrypt_person_display_name(db_container.cipher, dek, p) for p in person_rows]
        assert names == ["林总监"]
        assert "快递师傅" not in names
        assert decrypt_person_role_tag(db_container.cipher, dek, person_rows[0]) == "产品研发总监"

        # Verify direct upsert_reminder_for_fact explicit_recurrence contract
        now = db_container.clock.now()
        fid = new_id()
        fact_row = FactRow(
            id=fid,
            user_id=scope.user_id,
            person_id=lin_pid,
            record_id=None,
            capture_id=None,
            type=FactType.DATE.value,
            polarity=Polarity.NEUTRAL.value,
            time_status=TimeStatus.CURRENT.value,
            source_speaker=SourceSpeaker.NARRATOR.value,
            content_enc=db_container.cipher.encrypt_str(
                dek,
                "生日筹备节点确认",
                user_id=scope.user_id,
                table="facts",
                column="content_enc",
                row_id=fid,
            ),
            trigger_date=date(2027, 2, 10),
            is_lunar=False,
            status=FactStatus.CONFIRMED.value,
            created_by=CreatedBy.USER.value,
            valid_at=now,
            version=1,
            created_at=now,
            updated_at=now,
        )
        sess.add(fact_row)
        await sess.flush()

        # 1. explicit_recurrence="none" -> None
        rem_none = await upsert_reminder_for_fact(
            sess,
            scope=scope,
            dek=dek,
            cipher=db_container.cipher,
            fact=fact_row,
            fact_content="生日筹备节点确认",
            desired_status=ReminderStatus.ACTIVE,
            now=now,
            explicit_recurrence="none",
        )
        assert rem_none is None

        # 2. explicit_recurrence="once" -> ReminderRule.ONCE even though "生日" is in fact_content
        rem_once = await upsert_reminder_for_fact(
            sess,
            scope=scope,
            dek=dek,
            cipher=db_container.cipher,
            fact=fact_row,
            fact_content="生日筹备节点确认",
            desired_status=ReminderStatus.ACTIVE,
            now=now,
            explicit_recurrence="once",
        )
        assert rem_once is not None
        assert rem_once.rule == ReminderRule.ONCE.value

        # 3. explicit_recurrence=None (manual user edit) -> falls back to infer_reminder_rule -> YEARLY
        rem_manual = await upsert_reminder_for_fact(
            sess,
            scope=scope,
            dek=dek,
            cipher=db_container.cipher,
            fact=fact_row,
            fact_content="生日筹备节点确认",
            desired_status=ReminderStatus.ACTIVE,
            now=now,
            explicit_recurrence=None,
        )
        assert rem_manual is not None
        assert rem_manual.rule == ReminderRule.YEARLY.value


@pytest.mark.asyncio
async def test_homonym_person_journals_never_cross_bind_across_explicit_person_ids(
    db_container: AppContainer,
) -> None:
    """When two homonym contacts share an alias (`老陈` -> `陈明` & `陈叔`), a
    `person_journals` entry carrying an explicit `person_id` for Person A MUST NEVER
    fall through and cross-bind onto homonym Person B via normalized `person_mention`
    in either `CapturePipelineService` or `writeback_facts_from_chat_message`."""
    scope, token, dek = await _provision_user(db_container)
    chen_ming_id = await _seed_person(
        db_container, scope, dek, display_name="陈明", tier=Tier.CRYSTAL, aliases=("老陈",)
    )
    chen_shu_id = await _seed_person(
        db_container, scope, dek, display_name="陈叔", tier=Tier.CRYSTAL, aliases=("老陈",)
    )

    ming_body = "今天和大学同学陈明聊了转行做独立摄影师的打算。"
    shu_body = "顺路给长辈陈叔送了一盒今年新采的明前龙井。"

    def _extract(_scope: UserScope, _inp: ExtractRecordInput) -> ExtractRecordOutput:
        return ExtractRecordOutput(
            persons=[
                ExtractedPersonCandidate(
                    mention="陈明", matched_person_id=chen_ming_id, confidence=0.98
                ),
                ExtractedPersonCandidate(
                    mention="陈叔", matched_person_id=chen_shu_id, confidence=0.98
                ),
            ],
            # Both journals use shared alias `老陈`, with 陈明 listed FIRST!
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="老陈",
                    person_id=chen_ming_id,
                    card_title="陈明摄影近况",
                    journal_body=ming_body,
                ),
                ExtractedPersonJournal(
                    person_mention="老陈",
                    person_id=chen_shu_id,
                    card_title="给陈叔送明前龙井",
                    journal_body=shu_body,
                ),
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="陈明",
                    person_id=chen_ming_id,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.POSITIVE,
                    title="转行摄影",
                    content="打算转行做独立摄影师",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.96,
                ),
                ExtractedFactItem(
                    person_mention="陈叔",
                    person_id=chen_shu_id,
                    fact_type=FactType.PREFERENCE,
                    polarity=Polarity.POSITIVE,
                    title="爱喝龙井",
                    content="喜欢喝明前龙井",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.96,
                ),
            ],
        )

    gateway = ProgrammableV2Gateway(extract_handler=_extract)
    app = _build_app(db_container, gateway)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cap_resp = await client.post(
            "/v1/captures?sync=true",
            headers=_auth(token, idem="organ1-v2-homonym-journal-1"),
            json={
                "source": "text",
                "routeMode": "global",
                "text": f"{ming_body}{shu_body}",
            },
        )
        assert cap_resp.status_code == 201, cap_resp.text
        splits_by_name = {s["personName"]: s for s in cap_resp.json()["splits"]}
        assert splits_by_name["陈明"]["body"] == ming_body
        assert splits_by_name["陈叔"]["body"] == shu_body

    # Also verify companion writeback on 陈叔:
    # 1) skips journal bound to 陈明's UUID even though person_mention=="老陈" matches 陈叔's alias
    # 2) matches alias-normalized `person_id=None` journal and strips forbidden dev jargon
    msg_id = new_id()
    thread_id = new_id()
    wb_raw = "顺便记一下：陈叔平时最喜欢喝明前龙井，不喝浓普洱。"
    async with db_container.db.user_session(scope) as sess:
        now = db_container.clock.now()
        sess.add(
            ChatThreadRow(
                id=thread_id,
                user_id=scope.user_id,
                person_id=chen_shu_id,
                message_count=1,
                created_at=now,
                updated_at=now,
            )
        )
        await sess.flush()
        sess.add(
            ChatMessageRow(
                id=msg_id,
                user_id=scope.user_id,
                thread_id=thread_id,
                person_id=chen_shu_id,
                role="user",
                content_enc=db_container.cipher.encrypt_str(
                    dek,
                    wb_raw,
                    user_id=scope.user_id,
                    table="chat_messages",
                    column="content_enc",
                    row_id=msg_id,
                ),
                tier_snapshot=Tier.CRYSTAL.value,
                safety_category=SafetyCategory.NORMAL.value,
                has_unrecorded_gap=False,
            )
        )

    wb_gateway = ProgrammableV2Gateway(
        extract_handler=lambda _s, _p: ExtractRecordOutput(
            persons=[
                ExtractedPersonCandidate(
                    mention="老陈", matched_person_id=chen_shu_id, confidence=0.97
                )
            ],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="老陈",
                    person_id=chen_ming_id,
                    card_title="陈明专属错误卡片",
                    journal_body="这条属于陈明的卡片绝不能落到陈叔名下。",
                ),
                ExtractedPersonJournal(
                    person_mention="老陈",
                    person_id=None,
                    card_title="AI 提炼卡片：陈叔饮茶偏好",
                    journal_body="系统自动归档：陈叔平时最爱喝明前龙井，不喝浓普洱。",
                ),
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="老陈",
                    person_id=chen_shu_id,
                    fact_type=FactType.PREFERENCE,
                    polarity=Polarity.POSITIVE,
                    title="饮茶偏好",
                    content="平时最喜欢喝明前龙井",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.97,
                )
            ],
        )
    )
    wb_res = await writeback_facts_from_chat_message(
        db_container,
        scope=PersonScope(user_id=scope.user_id, person_id=chen_shu_id),
        message_id=msg_id,
        model_gateway=wb_gateway,
    )
    assert wb_res.record_ids

    async with db_container.db.user_session(scope) as sess:
        wb_rec = await sess.get(RecordRow, wb_res.record_ids[0])
        assert wb_rec is not None
        wb_title, wb_body, _ = decrypt_record_fields(db_container.cipher, dek, wb_rec)
        assert "陈明" not in wb_body
        assert "系统自动归档" not in wb_body
        assert "AI 提炼卡片" not in wb_title
        assert wb_title == "陈叔饮茶偏好"
        assert wb_body == "陈叔平时最爱喝明前龙井，不喝浓普洱。"
