"""Organ-2 Muse Cupid: social_circles & proactive_sparks RLS tables and encrypted living-page columns

Revision ID: 0004_organ2_muse_pages_sparks
Revises: 0003_p0_auth_revocation
Create Date: 2026-12-26 09:25:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_organ2_muse_pages_sparks"
down_revision: str | None = "0003_p0_auth_revocation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_preferences",
        sa.Column("cupid_soul_prefs_enc", sa.LargeBinary(), nullable=True),
    )
    op.add_column(
        "user_preferences",
        sa.Column(
            "proactive_interruption_bar",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.55"),
        ),
    )

    op.add_column(
        "persons",
        sa.Column("person_page_enc", sa.LargeBinary(), nullable=True),
    )
    op.add_column(
        "persons",
        sa.Column(
            "person_page_cursor_seq",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.add_column(
        "chat_messages",
        sa.Column(
            "excluded_from_context",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "chat_messages",
        sa.Column("proposed_cards_enc", sa.LargeBinary(), nullable=True),
    )

    op.create_table(
        "social_circles",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("display_name_enc", sa.LargeBinary(), nullable=False),
        sa.Column(
            "member_person_ids",
            sa.ARRAY(sa.UUID()),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
        sa.Column("circle_page_enc", sa.LargeBinary(), nullable=True),
        sa.Column(
            "source_cursor_seq",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "slug", name="uq_social_circles_user_slug"),
    )

    op.create_table(
        "proactive_sparks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("person_id", sa.UUID(), nullable=True),
        sa.Column("circle_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'open'"),
        ),
        sa.Column("utility_score", sa.Float(), nullable=False),
        sa.Column(
            "source_record_ids",
            sa.ARRAY(sa.UUID()),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
        sa.Column("payload_enc", sa.LargeBinary(), nullable=False),
        sa.Column("feedback_action", sa.String(length=24), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["circle_id"], ["social_circles.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["person_id"], ["persons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_proactive_sparks_user_status",
        "proactive_sparks",
        ["user_id", "status", "created_at"],
        unique=False,
    )

    for table_name in ("social_circles", "proactive_sparks"):
        op.execute(f'ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE "{table_name}" FORCE ROW LEVEL SECURITY')
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON "{table_name}"
                USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)
                WITH CHECK (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)
            """
        )

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE social_circles, proactive_sparks TO mindweave_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_system') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE social_circles, proactive_sparks TO mindweave_system;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_index("ix_proactive_sparks_user_status", table_name="proactive_sparks")
    op.drop_table("proactive_sparks")
    op.drop_table("social_circles")
    op.drop_column("chat_messages", "proposed_cards_enc")
    op.drop_column("chat_messages", "excluded_from_context")
    op.drop_column("persons", "person_page_cursor_seq")
    op.drop_column("persons", "person_page_enc")
    op.drop_column("user_preferences", "proactive_interruption_bar")
    op.drop_column("user_preferences", "cupid_soul_prefs_enc")
