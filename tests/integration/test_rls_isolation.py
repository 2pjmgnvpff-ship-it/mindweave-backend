"""Live PostgreSQL Row-Level Security (RLS) & Least-Privilege Role tests (Invariant I1 / P0-02)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from mindweave.core.dependencies import AppContainer
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    CaptureRow,
    ChatMessageRow,
    ChatThreadRow,
    ConsentRow,
    ConsumedReauthJtiRow,
    DeviceRow,
    FactRow,
    InboxItemRow,
    PersonRow,
    ProactiveSparkRow,
    RecordRow,
    ReminderRow,
    SocialCircleRow,
    TelemetryEventRow,
    UserKeyRow,
    UserPreferenceRow,
    UserRow,
)
from mindweave.shared.scopes import UserScope

_NON_RLS_TABLES: tuple[str, ...] = (
    "users",
    "auth_identities",
    "refresh_tokens",
    "email_otp_challenges",
    "background_jobs",
    "audit_log",
    "alembic_version",
)


def _is_insufficient_privilege(exc: BaseException) -> bool:
    raw = str(exc).lower()
    if "permission denied" in raw or "insufficientprivilege" in raw:
        return True
    orig = getattr(exc, "orig", None)
    if orig is not None:
        if orig.__class__.__name__ == "InsufficientPrivilegeError":
            return True
        if getattr(orig, "sqlstate", None) == "42501":
            return True
    return False


@pytest.mark.asyncio
async def test_postgres_rls_strictly_isolates_tenants_across_all_major_tables(
    db_container: AppContainer,
) -> None:
    now = datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC)
    user_a = new_id()
    user_b = new_id()
    person_a = new_id()
    person_b = new_id()
    cap_a = new_id()
    cap_b = new_id()
    rec_a = new_id()
    rec_b = new_id()
    fact_a = new_id()
    fact_b = new_id()
    inbox_a = new_id()
    inbox_b = new_id()
    rem_a = new_id()
    rem_b = new_id()
    thread_a = new_id()
    thread_b = new_id()
    msg_a = new_id()
    msg_b = new_id()
    circle_a = new_id()
    circle_b = new_id()
    spark_a = new_id()
    spark_b = new_id()
    consent_a = new_id()
    consent_b = new_id()
    device_a = new_id()
    device_b = new_id()
    jti_a = new_id()
    jti_b = new_id()
    tel_a = new_id()
    tel_b = new_id()

    async with db_container.db.system_session() as sys_sess:
        sys_sess.add_all([UserRow(id=user_a), UserRow(id=user_b)])

    scope_a = UserScope(user_a)

    for uid, pid, cid, rid, fid, iid, remid, tid, mid, scid, spid, csid, devid, jtid, telid in (
        (
            user_a,
            person_a,
            cap_a,
            rec_a,
            fact_a,
            inbox_a,
            rem_a,
            thread_a,
            msg_a,
            circle_a,
            spark_a,
            consent_a,
            device_a,
            jti_a,
            tel_a,
        ),
        (
            user_b,
            person_b,
            cap_b,
            rec_b,
            fact_b,
            inbox_b,
            rem_b,
            thread_b,
            msg_b,
            circle_b,
            spark_b,
            consent_b,
            device_b,
            jti_b,
            tel_b,
        ),
    ):
        async with db_container.db.user_session(UserScope(uid)) as sess:
            sess.add(UserKeyRow(user_id=uid, wrapped_dek=b"dek", kek_id="kek-v1", created_at=now))
            sess.add(UserPreferenceRow(user_id=uid, updated_at=now))
            sess.add(
                ConsentRow(
                    id=csid,
                    user_id=uid,
                    consent_kind="ai_processing",
                    policy_version="2026.12",
                    granted=True,
                    granted_at=now,
                )
            )
            sess.add(
                ConsumedReauthJtiRow(
                    jti=jtid,
                    user_id=uid,
                    consumed_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )
            sess.add(
                DeviceRow(
                    id=devid,
                    user_id=uid,
                    platform="ios_apns",
                    push_token_enc=b"tok",
                    token_hmac=devid.bytes,
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.add(
                PersonRow(
                    id=pid,
                    user_id=uid,
                    tier="gold",
                    rank="i",
                    display_name_enc=b"enc",
                    monogram="友",
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add(
                CaptureRow(
                    id=cid,
                    user_id=uid,
                    source="text",
                    route_mode="current",
                    scoped_person_id=pid,
                    status="completed",
                    raw_text_enc=b"cap",
                    idempotency_key=f"idem-{cid}",
                    created_at=now,
                )
            )
            await sess.flush()
            sess.add(
                RecordRow(
                    id=rid,
                    user_id=uid,
                    person_id=pid,
                    capture_id=cid,
                    kind="note",
                    title_enc=b"t",
                    body_enc=b"b",
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add(
                FactRow(
                    id=fid,
                    user_id=uid,
                    person_id=pid,
                    record_id=rid,
                    capture_id=cid,
                    type="like",
                    polarity="positive",
                    content_enc=b"f",
                    status="confirmed",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.add(
                InboxItemRow(
                    id=iid,
                    user_id=uid,
                    capture_id=cid,
                    person_id=pid,
                    kind="low_confidence",
                    status="open",
                    payload_enc=b"inb",
                    created_at=now,
                )
            )
            sess.add(
                ReminderRow(
                    id=remid,
                    user_id=uid,
                    person_id=pid,
                    title_enc=b"rem",
                    rule="one_shot",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            sess.add(
                ChatThreadRow(
                    id=tid,
                    user_id=uid,
                    person_id=pid,
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add(
                ChatMessageRow(
                    id=mid,
                    user_id=uid,
                    thread_id=tid,
                    person_id=pid,
                    role="user",
                    content_enc=b"msg",
                    tier_snapshot="gold",
                    created_at=now,
                )
            )
            sess.add(
                SocialCircleRow(
                    id=scid,
                    user_id=uid,
                    slug=f"circle-{scid.hex[:8]}",
                    display_name_enc=b"circle",
                    member_person_ids=[pid],
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add(
                ProactiveSparkRow(
                    id=spid,
                    user_id=uid,
                    person_id=pid,
                    circle_id=scid,
                    kind="story_followup",
                    utility_score=0.8,
                    payload_enc=b"sp",
                    created_at=now,
                )
            )
            sess.add(
                TelemetryEventRow(
                    id=telid,
                    user_id=uid,
                    event_name="ping",
                    metadata_json={},
                    occurred_at=now,
                    created_at=now,
                )
            )

    # Even without WHERE user_id = ..., PostgreSQL FORCE RLS ONLY returns user_a's rows across ALL tables!
    async with db_container.db.user_session(scope_a) as sess_a:
        assert [r.id for r in (await sess_a.scalars(select(PersonRow))).all()] == [person_a]
        assert [r.id for r in (await sess_a.scalars(select(CaptureRow))).all()] == [cap_a]
        assert [r.id for r in (await sess_a.scalars(select(RecordRow))).all()] == [rec_a]
        assert [r.id for r in (await sess_a.scalars(select(FactRow))).all()] == [fact_a]
        assert [r.id for r in (await sess_a.scalars(select(InboxItemRow))).all()] == [inbox_a]
        assert [r.id for r in (await sess_a.scalars(select(ReminderRow))).all()] == [rem_a]
        assert [r.id for r in (await sess_a.scalars(select(ChatThreadRow))).all()] == [thread_a]
        assert [r.id for r in (await sess_a.scalars(select(ChatMessageRow))).all()] == [msg_a]
        assert [r.id for r in (await sess_a.scalars(select(SocialCircleRow))).all()] == [circle_a]
        assert [r.id for r in (await sess_a.scalars(select(ProactiveSparkRow))).all()] == [spark_a]
        assert [r.id for r in (await sess_a.scalars(select(ConsentRow))).all()] == [consent_a]
        assert [r.id for r in (await sess_a.scalars(select(DeviceRow))).all()] == [device_a]
        assert [r.jti for r in (await sess_a.scalars(select(ConsumedReauthJtiRow))).all()] == [
            jti_a
        ]
        assert [r.id for r in (await sess_a.scalars(select(TelemetryEventRow))).all()] == [tel_a]
        assert [r.user_id for r in (await sess_a.scalars(select(UserKeyRow))).all()] == [user_a]
        assert [r.user_id for r in (await sess_a.scalars(select(UserPreferenceRow))).all()] == [
            user_a
        ]

    # Unauthenticated session on app_engine (no app.user_id set) sees ZERO rows across RLS tables
    async with db_container.db.unauthenticated_app_session() as anon_sess:
        assert (await anon_sess.scalars(select(PersonRow))).all() == []
        assert (await anon_sess.scalars(select(RecordRow))).all() == []
        assert (await anon_sess.scalars(select(ConsumedReauthJtiRow))).all() == []
        assert (await anon_sess.scalars(select(SocialCircleRow))).all() == []
        assert (await anon_sess.scalars(select(ProactiveSparkRow))).all() == []

    # Attempting to forge/insert a row for user_b while inside user_a's session is blocked by RLS WITH CHECK!
    with pytest.raises(DBAPIError):
        async with db_container.db.user_session(scope_a) as sess_a:
            sess_a.add(
                PersonRow(
                    id=new_id(),
                    user_id=user_b,
                    tier="crystal",
                    rank="m",
                    display_name_enc=b"forged",
                    monogram="陈",
                )
            )

    with pytest.raises(DBAPIError):
        async with db_container.db.user_session(scope_a) as sess_a:
            sess_a.add(
                ConsumedReauthJtiRow(
                    jti=new_id(),
                    user_id=user_b,
                    consumed_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )


@pytest.mark.asyncio
async def test_app_role_gets_insufficient_privilege_on_all_7_non_rls_tables(
    db_container: AppContainer,
) -> None:
    """P0-02: user_session (`mindweave_app`) MUST get InsufficientPrivilege on SELECT/INSERT/UPDATE/DELETE
    against all 7 non-RLS tables (`users`, `auth_identities`, `refresh_tokens`, `email_otp_challenges`,
    `background_jobs`, `audit_log`, `alembic_version`).
    """
    user_a = new_id()
    async with db_container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=user_a))

    scope_a = UserScope(user_a)
    dml_templates: dict[str, tuple[str, str, str, str]] = {
        "users": (
            "SELECT id FROM public.users LIMIT 1",
            "INSERT INTO public.users (id) VALUES (:rid)",
            "UPDATE public.users SET status = 'suspended' WHERE id = :uid",
            "DELETE FROM public.users WHERE id = :uid",
        ),
        "auth_identities": (
            "SELECT id FROM public.auth_identities LIMIT 1",
            "INSERT INTO public.auth_identities (id, user_id, provider, subject_hmac) VALUES (:rid, :uid, 'email', 'h')",
            "UPDATE public.auth_identities SET subject_hmac = 'x' WHERE user_id = :uid",
            "DELETE FROM public.auth_identities WHERE user_id = :uid",
        ),
        "refresh_tokens": (
            "SELECT id FROM public.refresh_tokens LIMIT 1",
            "INSERT INTO public.refresh_tokens (id, user_id, family_id, token_hash, expires_at) VALUES (:rid, :uid, :fid, 'h', now())",
            "UPDATE public.refresh_tokens SET revoked_at = now() WHERE user_id = :uid",
            "DELETE FROM public.refresh_tokens WHERE user_id = :uid",
        ),
        "email_otp_challenges": (
            "SELECT id FROM public.email_otp_challenges LIMIT 1",
            "INSERT INTO public.email_otp_challenges (id, email_hmac, purpose, otp_hash, expires_at) VALUES (:rid, E'\\\\x01', 'login', E'\\\\x02', now())",
            "UPDATE public.email_otp_challenges SET attempts = 99",
            "DELETE FROM public.email_otp_challenges",
        ),
        "background_jobs": (
            "SELECT id FROM public.background_jobs LIMIT 1",
            "INSERT INTO public.background_jobs (id, user_id, task_name) VALUES (:rid, :uid, 'forged.task')",
            "UPDATE public.background_jobs SET status = 'cancelled'",
            "DELETE FROM public.background_jobs",
        ),
        "audit_log": (
            "SELECT id FROM public.audit_log LIMIT 1",
            "INSERT INTO public.audit_log (id, actor_user_hash, action, target_type, target_id) VALUES (:rid, 'h', 'forged', 'user', 'x')",
            "UPDATE public.audit_log SET action = 'tampered'",
            "DELETE FROM public.audit_log",
        ),
        "alembic_version": (
            "SELECT version_num FROM public.alembic_version LIMIT 1",
            "INSERT INTO public.alembic_version (version_num) VALUES ('forged')",
            "UPDATE public.alembic_version SET version_num = 'forged'",
            "DELETE FROM public.alembic_version",
        ),
    }

    assert set(dml_templates.keys()) == set(_NON_RLS_TABLES)

    for tbl_name, statements in dml_templates.items():
        for op_name, sql in zip(("SELECT", "INSERT", "UPDATE", "DELETE"), statements, strict=True):
            with pytest.raises((ProgrammingError, DBAPIError)) as exc_info:
                async with db_container.db.user_session(scope_a) as sess_a:
                    await sess_a.execute(
                        text(sql),
                        {"uid": str(user_a), "rid": str(new_id()), "fid": str(new_id())},
                    )
            assert _is_insufficient_privilege(exc_info.value), (
                f"Expected InsufficientPrivilege for {op_name} on {tbl_name!r}, "
                f"got: {exc_info.value!r}"
            )
