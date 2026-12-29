"""Harden mindweave_app least-privilege grants by revoking all access on non-RLS system tables.

Revision ID: 0005_harden_app_role_privileges
Revises: 0004_organ2_muse_pages_sparks
Create Date: 2026-12-29 07:15:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_harden_app_role_privileges"
down_revision: str | None = "0004_organ2_muse_pages_sparks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NON_RLS_SYSTEM_TABLES: tuple[str, ...] = (
    "users",
    "auth_identities",
    "refresh_tokens",
    "email_otp_challenges",
    "background_jobs",
    "audit_log",
    "alembic_version",
)

_RLS_PROTECTED_TABLES: tuple[str, ...] = (
    "user_keys",
    "user_preferences",
    "consents",
    "consumed_reauth_jtis",
    "devices",
    "persons",
    "person_aliases",
    "captures",
    "records",
    "facts",
    "inbox_items",
    "reminders",
    "reminder_deliveries",
    "chat_threads",
    "chat_messages",
    "chat_citations",
    "social_circles",
    "proactive_sparks",
    "ai_calls",
    "export_jobs",
    "telemetry_events",
    "idempotency_keys",
)


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app') THEN
                REVOKE ALL PRIVILEGES ON TABLE
                    public."users",
                    public."auth_identities",
                    public."refresh_tokens",
                    public."email_otp_challenges",
                    public."background_jobs",
                    public."audit_log",
                    public."alembic_version"
                FROM mindweave_app;

                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
                    public."user_keys",
                    public."user_preferences",
                    public."consents",
                    public."consumed_reauth_jtis",
                    public."devices",
                    public."persons",
                    public."person_aliases",
                    public."captures",
                    public."records",
                    public."facts",
                    public."inbox_items",
                    public."reminders",
                    public."reminder_deliveries",
                    public."chat_threads",
                    public."chat_messages",
                    public."chat_citations",
                    public."social_circles",
                    public."proactive_sparks",
                    public."ai_calls",
                    public."export_jobs",
                    public."telemetry_events",
                    public."idempotency_keys"
                TO mindweave_app;

                BEGIN
                    ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public
                        REVOKE ALL ON TABLES FROM mindweave_app;
                EXCEPTION
                    WHEN insufficient_privilege THEN
                        RAISE NOTICE 'Skipping ALTER DEFAULT PRIVILEGES REVOKE for mindweave_app';
                END;
            END IF;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_system') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public
                    TO mindweave_system;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
                    public."users",
                    public."auth_identities",
                    public."refresh_tokens",
                    public."email_otp_challenges",
                    public."background_jobs",
                    public."audit_log",
                    public."alembic_version"
                TO mindweave_app;

                BEGIN
                    ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public
                        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mindweave_app;
                EXCEPTION
                    WHEN insufficient_privilege THEN
                        RAISE NOTICE 'Skipping ALTER DEFAULT PRIVILEGES GRANT for mindweave_app';
                END;
            END IF;
        END
        $$;
        """
    )
