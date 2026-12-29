"""PostgreSQL RLS isolation and Data Rights export/deletion parity tests for Organ-2 tables & columns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError

from mindweave.core.dependencies import AppContainer
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    RLS_PROTECTED_TABLES,
    ChatMessageRow,
    ChatThreadRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    SocialCircleRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.modules.data_rights.infra.repository import DataRightsRepository
from mindweave.shared.data_rights_registry import data_rights_registry
from mindweave.shared.enums import UNASSIGNED_PERSON_SLUG
from mindweave.shared.scopes import UserScope


@pytest.mark.asyncio
async def test_social_circles_and_proactive_sparks_enforce_rls_and_export_cleanly(
    db_container: AppContainer,
) -> None:
    assert "social_circles" in RLS_PROTECTED_TABLES
    assert "proactive_sparks" in RLS_PROTECTED_TABLES
    assert len(RLS_PROTECTED_TABLES) == 22

    registrations = data_rights_registry.all_registrations()
    assert registrations["social_circles"].export_section == "socialCircles"
    assert registrations["social_circles"].deletion_strategy == "cascade_from_users"
    assert registrations["proactive_sparks"].export_section == "proactiveSparks"
    assert registrations["proactive_sparks"].deletion_strategy == "cascade_from_users"

    now = datetime(2026, 12, 26, 8, 0, 0, tzinfo=UTC)
    user_a = new_id()
    user_b = new_id()
    scope_a = UserScope(user_a)
    scope_b = UserScope(user_b)

    wrapped_a, kek_a = db_container.cipher.generate_wrapped_dek(user_a)
    dek_a = db_container.cipher.load_dek(user_id=user_a, wrapped_dek=wrapped_a, kek_id=kek_a)
    wrapped_b, kek_b = db_container.cipher.generate_wrapped_dek(user_b)
    dek_b = db_container.cipher.load_dek(user_id=user_b, wrapped_dek=wrapped_b, kek_id=kek_b)

    async with db_container.db.system_session() as sys_sess:
        sys_sess.add_all(
            [
                UserRow(id=user_a, status="active", created_at=now, updated_at=now),
                UserRow(id=user_b, status="active", created_at=now, updated_at=now),
            ]
        )

    person_a_active = new_id()
    person_a_deleted = new_id()
    person_a_unassigned = new_id()
    record_a_active = new_id()
    record_a_deleted = new_id()
    thread_a = new_id()
    msg_a = new_id()
    circle_a_active = new_id()
    circle_a_deleted = new_id()
    spark_a_active = new_id()
    spark_a_for_deleted_person = new_id()
    spark_a_for_deleted_record = new_id()
    spark_a_for_deleted_circle = new_id()

    person_b = new_id()
    circle_b = new_id()
    spark_b = new_id()

    soul_prefs_payload = {
        "preferred_warmth": "crisp",
        "directness_level": "direct",
        "humor_style": "dry",
        "disliked_phrases": ["你要学会课题分离"],
        "explicit_user_rules": ["跟我说话直接一点不用铺垫"],
    }
    person_page_payload = {
        "person_id": str(person_a_active),
        "relationship_arc": "大学同寝室死党，周四晚固定一起排练乐队。",
        "shared_milestones": [
            {
                "record_id": str(record_a_active),
                "happened_on": "2026-11-20",
                "summary": "排练室通宵改贝斯编曲",
            },
            {
                "record_id": str(record_a_deleted),
                "happened_on": "2026-11-19",
                "summary": "SecretDeletedMilestoneShouldBeScrubbed",
            },
        ],
        "practical_notes": ["不吃香菜"],
        "epistemic_gaps": [],
        "user_pinned_overrides": ["千万别催他换工作"],
        "source_cursor_seq": 4,
    }
    circle_page_payload = {
        "circle_id": str(circle_a_active),
        "slug": "band-crew",
        "display_name": "周四排练乐队小分队",
        "member_person_ids": [str(person_a_active), str(person_a_deleted)],
        "circle_vibe": "周四晚排练独立摇滚的死党局",
        "group_dynamics": [],
        "shared_episodes": [
            {
                "record_id": str(record_a_active),
                "happened_on": "2026-11-20",
                "summary": "全员通宵排练",
            },
            {
                "record_id": str(record_a_deleted),
                "happened_on": "2026-11-19",
                "summary": "SecretDeletedCircleEpisodeShouldBeScrubbed",
            },
        ],
        "user_locked_fields": ["circle_vibe"],
        "source_cursor_seq": 3,
    }
    proposed_cards_payload = [
        {
            "cardId": str(new_id()),
            "kind": "hangout_plan",
            "title": "周五Livehouse约局草稿",
            "previewBody": "周五晚八点育音堂见？",
            "targetPersonIds": [str(person_a_active)],
            "status": "proposed",
        },
        {
            "cardId": str(new_id()),
            "kind": "draft_reply",
            "title": "SecretDeletedPersonCardShouldBeScrubbed",
            "previewBody": "不应导出的已删人物卡片",
            "targetPersonIds": [str(person_a_deleted)],
            "status": "proposed",
        },
    ]
    spark_payload = {
        "title": "阿泽上周面试后续",
        "body": "阿泽上周四去面那家游戏工作室，要不要顺口问问他面得咋样？",
    }

    async with db_container.db.user_session(scope_a) as sess_a:
        sess_a.add(UserKeyRow(user_id=user_a, wrapped_dek=wrapped_a, kek_id=kek_a, created_at=now))
        sess_a.add(
            UserPreferenceRow(
                user_id=user_a,
                cupid_soul_prefs_enc=db_container.cipher.encrypt_json(
                    dek_a,
                    soul_prefs_payload,
                    user_id=user_a,
                    table="user_preferences",
                    column="cupid_soul_prefs_enc",
                    row_id=user_a,
                ),
                proactive_interruption_bar=0.63,
                updated_at=now,
            )
        )
        sess_a.add_all(
            [
                PersonRow(
                    id=person_a_active,
                    user_id=user_a,
                    slug="aze",
                    tier="gold",
                    rank="i",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "阿泽",
                        user_id=user_a,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_a_active,
                    ),
                    monogram="泽",
                    person_page_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        person_page_payload,
                        user_id=user_a,
                        table="persons",
                        column="person_page_enc",
                        row_id=person_a_active,
                    ),
                    person_page_cursor_seq=4,
                    created_at=now,
                    updated_at=now,
                ),
                PersonRow(
                    id=person_a_deleted,
                    user_id=user_a,
                    slug="ex-hidden",
                    tier="silver",
                    rank="m",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "已删前任",
                        user_id=user_a,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_a_deleted,
                    ),
                    monogram="前",
                    deleted_at=now,
                    created_at=now,
                    updated_at=now,
                ),
                PersonRow(
                    id=person_a_unassigned,
                    user_id=user_a,
                    slug=UNASSIGNED_PERSON_SLUG,
                    tier="crystal",
                    rank="zzzz",
                    state="provisional",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "待归档",
                        user_id=user_a,
                        table="persons",
                        column="display_name_enc",
                        row_id=person_a_unassigned,
                    ),
                    monogram="待",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await sess_a.flush()

        sess_a.add_all(
            [
                RecordRow(
                    id=record_a_active,
                    user_id=user_a,
                    person_id=person_a_active,
                    kind="note",
                    title_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "排练室改曲",
                        user_id=user_a,
                        table="records",
                        column="title_enc",
                        row_id=record_a_active,
                    ),
                    body_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "阿泽把副歌贝斯线改得超帅，还说明天去面游戏工作室",
                        user_id=user_a,
                        table="records",
                        column="body_enc",
                        row_id=record_a_active,
                    ),
                    created_at=now,
                    updated_at=now,
                ),
                RecordRow(
                    id=record_a_deleted,
                    user_id=user_a,
                    person_id=person_a_active,
                    kind="note",
                    title_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "已删除秘密便签",
                        user_id=user_a,
                        table="records",
                        column="title_enc",
                        row_id=record_a_deleted,
                    ),
                    body_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "绝不应导出的已删记录SecretDeletedRec",
                        user_id=user_a,
                        table="records",
                        column="body_enc",
                        row_id=record_a_deleted,
                    ),
                    deleted_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await sess_a.flush()

        sess_a.add(
            ChatThreadRow(
                id=thread_a,
                user_id=user_a,
                person_id=person_a_active,
                message_count=1,
                created_at=now,
                updated_at=now,
            )
        )
        await sess_a.flush()

        msg_a_forgotten = new_id()
        sess_a.add_all(
            [
                ChatMessageRow(
                    id=msg_a,
                    user_id=user_a,
                    thread_id=thread_a,
                    person_id=person_a_active,
                    role="assistant",
                    content_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "要不要周五约阿泽去育音堂听演出？",
                        user_id=user_a,
                        table="chat_messages",
                        column="content_enc",
                        row_id=msg_a,
                    ),
                    excluded_from_context=False,
                    proposed_cards_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        proposed_cards_payload,
                        user_id=user_a,
                        table="chat_messages",
                        column="proposed_cards_enc",
                        row_id=msg_a,
                    ),
                    referenced_record_ids=[record_a_active],
                    tier_snapshot="gold",
                    created_at=now,
                ),
                ChatMessageRow(
                    id=msg_a_forgotten,
                    user_id=user_a,
                    thread_id=thread_a,
                    person_id=person_a_active,
                    role="user",
                    content_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "这段已遗忘的私密对话绝不能出现在数据导出里",
                        user_id=user_a,
                        table="chat_messages",
                        column="content_enc",
                        row_id=msg_a_forgotten,
                    ),
                    excluded_from_context=True,
                    referenced_record_ids=[],
                    tier_snapshot="gold",
                    created_at=now,
                ),
            ]
        )
        sess_a.add_all(
            [
                SocialCircleRow(
                    id=circle_a_active,
                    user_id=user_a,
                    slug="band-crew",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "周四排练乐队小分队",
                        user_id=user_a,
                        table="social_circles",
                        column="display_name_enc",
                        row_id=circle_a_active,
                    ),
                    member_person_ids=[
                        person_a_active,
                        person_a_deleted,
                        person_a_unassigned,
                    ],
                    circle_page_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        circle_page_payload,
                        user_id=user_a,
                        table="social_circles",
                        column="circle_page_enc",
                        row_id=circle_a_active,
                    ),
                    source_cursor_seq=3,
                    version=2,
                    deleted_at=None,
                    created_at=now,
                    updated_at=now,
                ),
                SocialCircleRow(
                    id=circle_a_deleted,
                    user_id=user_a,
                    slug="old-deleted-circle",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek_a,
                        "已解散旧群SecretDeletedCircle",
                        user_id=user_a,
                        table="social_circles",
                        column="display_name_enc",
                        row_id=circle_a_deleted,
                    ),
                    member_person_ids=[person_a_active],
                    deleted_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await sess_a.flush()

        sess_a.add_all(
            [
                ProactiveSparkRow(
                    id=spark_a_active,
                    user_id=user_a,
                    person_id=person_a_active,
                    circle_id=circle_a_active,
                    kind="story_followup",
                    status="open",
                    utility_score=0.74,
                    source_record_ids=[record_a_active],
                    payload_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        spark_payload,
                        user_id=user_a,
                        table="proactive_sparks",
                        column="payload_enc",
                        row_id=spark_a_active,
                    ),
                    expires_at=now + timedelta(days=3),
                    created_at=now,
                ),
                ProactiveSparkRow(
                    id=spark_a_for_deleted_person,
                    user_id=user_a,
                    person_id=person_a_deleted,
                    circle_id=None,
                    kind="story_followup",
                    status="open",
                    utility_score=0.80,
                    source_record_ids=[],
                    payload_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        {"title": "SecretDeletedPersonSpark"},
                        user_id=user_a,
                        table="proactive_sparks",
                        column="payload_enc",
                        row_id=spark_a_for_deleted_person,
                    ),
                    created_at=now,
                ),
                ProactiveSparkRow(
                    id=spark_a_for_deleted_record,
                    user_id=user_a,
                    person_id=person_a_active,
                    circle_id=None,
                    kind="story_followup",
                    status="open",
                    utility_score=0.78,
                    source_record_ids=[record_a_deleted],
                    payload_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        {"title": "SecretDeletedRecordSpark"},
                        user_id=user_a,
                        table="proactive_sparks",
                        column="payload_enc",
                        row_id=spark_a_for_deleted_record,
                    ),
                    created_at=now,
                ),
                ProactiveSparkRow(
                    id=spark_a_for_deleted_circle,
                    user_id=user_a,
                    person_id=None,
                    circle_id=circle_a_deleted,
                    kind="circle_reunion",
                    status="open",
                    utility_score=0.76,
                    source_record_ids=[record_a_active],
                    payload_enc=db_container.cipher.encrypt_json(
                        dek_a,
                        {"title": "SecretDeletedCircleSpark"},
                        user_id=user_a,
                        table="proactive_sparks",
                        column="payload_enc",
                        row_id=spark_a_for_deleted_circle,
                    ),
                    created_at=now,
                ),
            ]
        )

    # Seed User B data and verify defaults on new columns
    async with db_container.db.user_session(scope_b) as sess_b:
        sess_b.add(UserKeyRow(user_id=user_b, wrapped_dek=wrapped_b, kek_id=kek_b, created_at=now))
        sess_b.add(UserPreferenceRow(user_id=user_b, updated_at=now))
        sess_b.add(
            PersonRow(
                id=person_b,
                user_id=user_b,
                tier="gold",
                rank="i",
                display_name_enc=db_container.cipher.encrypt_str(
                    dek_b,
                    "苏敏",
                    user_id=user_b,
                    table="persons",
                    column="display_name_enc",
                    row_id=person_b,
                ),
                monogram="苏",
                created_at=now,
                updated_at=now,
            )
        )
        await sess_b.flush()
        sess_b.add(
            SocialCircleRow(
                id=circle_b,
                user_id=user_b,
                slug="roommates-402",
                display_name_enc=db_container.cipher.encrypt_str(
                    dek_b,
                    "402寝室姐妹",
                    user_id=user_b,
                    table="social_circles",
                    column="display_name_enc",
                    row_id=circle_b,
                ),
                member_person_ids=[person_b],
                created_at=now,
                updated_at=now,
            )
        )
        await sess_b.flush()
        sess_b.add(
            ProactiveSparkRow(
                id=spark_b,
                user_id=user_b,
                person_id=person_b,
                circle_id=circle_b,
                kind="warm_milestone",
                utility_score=0.69,
                source_record_ids=[],
                payload_enc=db_container.cipher.encrypt_json(
                    dek_b,
                    {"title": "苏敏毕业旅行一周年"},
                    user_id=user_b,
                    table="proactive_sparks",
                    column="payload_enc",
                    row_id=spark_b,
                ),
                created_at=now,
            )
        )

    # 1. RLS tenant isolation: User B session sees ONLY User B rows (0 rows of User A!)
    async with db_container.db.user_session(scope_b) as sess_b:
        b_circles = (await sess_b.scalars(select(SocialCircleRow))).all()
        assert [c.id for c in b_circles] == [circle_b]
        b_sparks = (await sess_b.scalars(select(ProactiveSparkRow))).all()
        assert [s.id for s in b_sparks] == [spark_b]

        b_pref = await sess_b.get(UserPreferenceRow, user_b)
        assert b_pref is not None
        assert b_pref.cupid_soul_prefs_enc is None
        assert b_pref.proactive_interruption_bar == pytest.approx(0.55)

        b_person = await sess_b.get(PersonRow, person_b)
        assert b_person is not None
        assert b_person.person_page_enc is None
        assert b_person.person_page_cursor_seq == 0

    # Unauthenticated app session sees 0 rows on both new RLS tables
    async with db_container.db.unauthenticated_app_session() as anon_sess:
        assert (await anon_sess.scalars(select(SocialCircleRow))).all() == []
        assert (await anon_sess.scalars(select(ProactiveSparkRow))).all() == []

    # Forged cross-tenant INSERT on social_circles & proactive_sparks is blocked by RLS WITH CHECK
    with pytest.raises(DBAPIError):
        async with db_container.db.user_session(scope_a) as sess_a:
            sess_a.add(
                SocialCircleRow(
                    id=new_id(),
                    user_id=user_b,
                    slug="forged-circle",
                    display_name_enc=b"forged",
                )
            )

    with pytest.raises(DBAPIError):
        async with db_container.db.user_session(scope_a) as sess_a:
            sess_a.add(
                ProactiveSparkRow(
                    id=new_id(),
                    user_id=user_b,
                    kind="story_followup",
                    utility_score=0.9,
                    payload_enc=b"forged",
                )
            )

    # 2. DataRightsRepository export decryption & soft-delete / hidden-ID filtering for User A
    repo = DataRightsRepository()
    async with (
        db_container.db.user_session(scope_a) as user_sess_a,
        db_container.db.system_session() as sys_sess,
    ):
        sections, _, _ = await repo.collect_exportable_user_data(
            user_sess_a,
            sys_sess,
            scope=scope_a,
            cipher=db_container.cipher,
            dek=dek_a,
        )

    assert sections["preferences"]["cupidSoulPrefs"] == soul_prefs_payload
    assert sections["preferences"]["proactiveInterruptionBar"] == pytest.approx(0.63)

    assert len(sections["persons"]) == 1
    exported_person = sections["persons"][0]
    assert exported_person["id"] == str(person_a_active)
    assert exported_person["personPage"] == {
        **person_page_payload,
        "shared_milestones": [person_page_payload["shared_milestones"][0]],
    }
    assert exported_person["personPageCursorSeq"] == 4

    assert len(sections["chatMessages"]) == 1
    exported_msg = sections["chatMessages"][0]
    assert exported_msg["id"] == str(msg_a)
    assert exported_msg["excludedFromContext"] is False
    assert exported_msg["proposedCards"] == [proposed_cards_payload[0]]

    assert len(sections["socialCircles"]) == 1
    exported_circle = sections["socialCircles"][0]
    assert exported_circle["id"] == str(circle_a_active)
    assert exported_circle["slug"] == "band-crew"
    assert exported_circle["displayName"] == "周四排练乐队小分队"
    assert exported_circle["memberPersonIds"] == [str(person_a_active)]
    assert exported_circle["circlePage"] == {
        **circle_page_payload,
        "member_person_ids": [str(person_a_active)],
        "shared_episodes": [circle_page_payload["shared_episodes"][0]],
    }
    assert exported_circle["sourceCursorSeq"] == 3
    assert exported_circle["version"] == 2

    assert len(sections["proactiveSparks"]) == 1
    exported_spark = sections["proactiveSparks"][0]
    assert exported_spark["id"] == str(spark_a_active)
    assert exported_spark["personId"] == str(person_a_active)
    assert exported_spark["circleId"] == str(circle_a_active)
    assert exported_spark["kind"] == "story_followup"
    assert exported_spark["status"] == "open"
    assert exported_spark["utilityScore"] == pytest.approx(0.74)
    assert exported_spark["sourceRecordIds"] == [str(record_a_active)]
    assert exported_spark["payload"] == spark_payload

    # 3. Physical cascade deletion of User A cleans social_circles & proactive_sparks while preserving User B
    async with db_container.db.system_session() as sys_sess:
        await repo.cancel_queued_jobs_and_delete_user(
            sys_sess,
            user_id=user_a,
            now=now,
        )

    async with db_container.db.system_session() as sys_sess:
        assert (
            await sys_sess.scalar(
                select(func.count())
                .select_from(SocialCircleRow)
                .where(SocialCircleRow.user_id == user_a)
            )
            == 0
        )
        assert (
            await sys_sess.scalar(
                select(func.count())
                .select_from(ProactiveSparkRow)
                .where(ProactiveSparkRow.user_id == user_a)
            )
            == 0
        )
        assert (
            await sys_sess.scalar(
                select(func.count())
                .select_from(SocialCircleRow)
                .where(SocialCircleRow.user_id == user_b)
            )
            == 1
        )
        assert (
            await sys_sess.scalar(
                select(func.count())
                .select_from(ProactiveSparkRow)
                .where(ProactiveSparkRow.user_id == user_b)
            )
            == 1
        )


@pytest.mark.asyncio
async def test_export_scrubs_rec_prefixed_ids_peer_card_claims_and_circle_group_dynamics(
    db_container: AppContainer,
) -> None:
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    uid = new_id()
    scope = UserScope(uid)
    wrapped, kek = db_container.cipher.generate_wrapped_dek(uid)
    dek = db_container.cipher.load_dek(user_id=uid, wrapped_dek=wrapped, kek_id=kek)

    async with db_container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=uid, status="active", created_at=now, updated_at=now))

    pid_aze = new_id()
    pid_man = new_id()
    rec_keep_1 = new_id()
    rec_keep_2 = new_id()
    rec_deleted = new_id()
    rec_held = new_id()
    cid_band = new_id()

    person_aze_page = {
        "person_id": str(pid_aze),
        "relationship_arc": "乐队贝斯手老搭子",
        "shared_milestones": [
            {
                "record_id": f"rec_{rec_keep_1}",
                "happened_on": "2026-12-01",
                "summary": "保留里程碑1",
            },
            {
                "record_id": f"rec_{rec_deleted}",
                "happened_on": "2026-12-05",
                "summary": "DeletedPrefixedMilestoneMustBeScrubbed",
            },
        ],
        "peer_card": {
            "surface_persona": "慢热重义气",
            "behavioral_contrasts": [
                {
                    "claim": "KeepClaimWithTwoSurvivingAfterScrub",
                    "evidence_record_ids": [
                        f"rec_{rec_keep_1}",
                        f"rec_{rec_keep_2}",
                        f"rec_{rec_deleted}",
                    ],
                    "confidence": 0.91,
                }
            ],
            "unspoken_needs": [
                {
                    "claim": "DropClaimLeftWithOnlyOneRecord",
                    "evidence_record_ids": [f"rec_{rec_keep_1}", f"rec_{rec_deleted}"],
                    "confidence": 0.85,
                }
            ],
            "landmines": [
                {
                    "claim": "DropHeldLandmineClaim",
                    "evidence_record_ids": [f"rec_{rec_keep_2}", f"rec_{rec_held}"],
                    "confidence": 0.88,
                }
            ],
            "source_cursor_seq": 4,
            "generated_at": now.isoformat(),
        },
        "source_cursor_seq": 4,
    }

    # Second person whose peer_card has NO surviving >=2-evidence claims -> peer_card MUST become None!
    person_man_page = {
        "person_id": str(pid_man),
        "relationship_arc": "乐队主唱",
        "shared_milestones": [
            {
                "record_id": f"rec_{rec_held}",
                "happened_on": "2026-12-06",
                "summary": "HeldPrefixedMilestoneMustBeScrubbed",
            }
        ],
        "peer_card": {
            "surface_persona": "DerivedFromDeletedPersonaMustDropToNone",
            "behavioral_contrasts": [
                {
                    "claim": "OnlyOneSurvivingMustDropWholeCard",
                    "evidence_record_ids": [f"rec_{rec_keep_1}", f"rec_{rec_deleted}"],
                    "confidence": 0.84,
                }
            ],
            "unspoken_needs": [],
            "landmines": [],
            "source_cursor_seq": 2,
            "generated_at": now.isoformat(),
        },
        "source_cursor_seq": 2,
    }

    circle_band_page = {
        "circle_id": str(cid_band),
        "slug": "band-crew",
        "display_name": "周四乐队",
        "member_person_ids": [str(pid_aze), str(pid_man)],
        "circle_vibe": "固定排练局",
        "group_dynamics": [
            {
                "claim": "SurvivingCircleDynamic",
                "evidence_record_ids": [
                    f"rec_{rec_keep_1}",
                    f"rec_{rec_keep_2}",
                    f"rec_{rec_deleted}",
                ],
                "confidence": 0.9,
            },
            {
                "claim": "DroppedUnderEvidencedCircleDynamic",
                "evidence_record_ids": [f"rec_{rec_keep_1}", f"rec_{rec_held}"],
                "confidence": 0.82,
            },
        ],
        "shared_episodes": [
            {
                "record_id": f"rec_{rec_keep_1}",
                "happened_on": "2026-12-01",
                "summary": "保留圈子活动",
            },
            {
                "record_id": f"rec_{rec_deleted}",
                "happened_on": "2026-12-05",
                "summary": "DeletedPrefixedCircleEpisodeMustBeScrubbed",
            },
            {
                "record_id": f"rec_{rec_held}",
                "happened_on": "2026-12-06",
                "summary": "HeldPrefixedCircleEpisodeMustBeScrubbed",
            },
        ],
        "user_locked_fields": [],
        "source_cursor_seq": 4,
    }

    async with db_container.db.user_session(scope) as sess:
        sess.add(UserKeyRow(user_id=uid, wrapped_dek=wrapped, kek_id=kek, created_at=now))
        sess.add_all(
            [
                PersonRow(
                    id=pid_aze,
                    user_id=uid,
                    slug="aze",
                    tier="gold",
                    rank="a",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek,
                        "阿泽",
                        user_id=uid,
                        table="persons",
                        column="display_name_enc",
                        row_id=pid_aze,
                    ),
                    monogram="泽",
                    person_page_enc=db_container.cipher.encrypt_json(
                        dek,
                        person_aze_page,
                        user_id=uid,
                        table="persons",
                        column="person_page_enc",
                        row_id=pid_aze,
                    ),
                    created_at=now,
                    updated_at=now,
                ),
                PersonRow(
                    id=pid_man,
                    user_id=uid,
                    slug="manman",
                    tier="gold",
                    rank="b",
                    display_name_enc=db_container.cipher.encrypt_str(
                        dek,
                        "漫漫",
                        user_id=uid,
                        table="persons",
                        column="display_name_enc",
                        row_id=pid_man,
                    ),
                    monogram="漫",
                    person_page_enc=db_container.cipher.encrypt_json(
                        dek,
                        person_man_page,
                        user_id=uid,
                        table="persons",
                        column="person_page_enc",
                        row_id=pid_man,
                    ),
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await sess.flush()

        for rid, owner_pid, is_del, rev_state, label in (
            (rec_keep_1, pid_aze, False, "active", "保留1"),
            (rec_keep_2, pid_aze, False, "active", "保留2"),
            (rec_deleted, pid_aze, True, "active", "已软删"),
            (rec_held, pid_man, False, "held", "隔离区held"),
        ):
            sess.add(
                RecordRow(
                    id=rid,
                    user_id=uid,
                    person_id=owner_pid,
                    kind="note",
                    title_enc=db_container.cipher.encrypt_str(
                        dek, label, user_id=uid, table="records", column="title_enc", row_id=rid
                    ),
                    body_enc=db_container.cipher.encrypt_str(
                        dek, label, user_id=uid, table="records", column="body_enc", row_id=rid
                    ),
                    review_state=rev_state,
                    deleted_at=now if is_del else None,
                    created_at=now,
                    updated_at=now,
                )
            )
        await sess.flush()

        sess.add(
            SocialCircleRow(
                id=cid_band,
                user_id=uid,
                slug="band-crew",
                display_name_enc=db_container.cipher.encrypt_str(
                    dek,
                    "周四乐队",
                    user_id=uid,
                    table="social_circles",
                    column="display_name_enc",
                    row_id=cid_band,
                ),
                member_person_ids=[pid_aze, pid_man],
                circle_page_enc=db_container.cipher.encrypt_json(
                    dek,
                    circle_band_page,
                    user_id=uid,
                    table="social_circles",
                    column="circle_page_enc",
                    row_id=cid_band,
                ),
                source_cursor_seq=4,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    repo = DataRightsRepository()
    async with (
        db_container.db.user_session(scope) as u_sess,
        db_container.db.system_session() as s_sess,
    ):
        sections, _, _ = await repo.collect_exportable_user_data(
            u_sess,
            s_sess,
            scope=scope,
            cipher=db_container.cipher,
            dek=dek,
        )

    import json as _json

    export_blob = _json.dumps(sections, ensure_ascii=False)
    assert str(rec_deleted) not in export_blob
    assert str(rec_held) not in export_blob
    assert "DeletedPrefixedMilestoneMustBeScrubbed" not in export_blob
    assert "HeldPrefixedMilestoneMustBeScrubbed" not in export_blob
    assert "DropClaimLeftWithOnlyOneRecord" not in export_blob
    assert "DropHeldLandmineClaim" not in export_blob
    assert "DerivedFromDeletedPersonaMustDropToNone" not in export_blob
    assert "DroppedUnderEvidencedCircleDynamic" not in export_blob

    by_pid = {p["id"]: p for p in sections["persons"]}
    aze_exported_card = by_pid[str(pid_aze)]["personPage"]["peer_card"]
    assert aze_exported_card is not None
    assert len(aze_exported_card["behavioral_contrasts"]) == 1
    assert aze_exported_card["behavioral_contrasts"][0]["evidence_record_ids"] == [
        f"rec_{rec_keep_1}",
        f"rec_{rec_keep_2}",
    ]
    assert aze_exported_card["unspoken_needs"] == []
    assert aze_exported_card["landmines"] == []
    assert by_pid[str(pid_man)]["personPage"]["peer_card"] is None

    exported_cpage = sections["socialCircles"][0]["circlePage"]
    assert len(exported_cpage["shared_episodes"]) == 1
    assert exported_cpage["shared_episodes"][0]["record_id"] == f"rec_{rec_keep_1}"
    assert len(exported_cpage["group_dynamics"]) == 1
    assert exported_cpage["group_dynamics"][0]["evidence_record_ids"] == [
        f"rec_{rec_keep_1}",
        f"rec_{rec_keep_2}",
    ]
