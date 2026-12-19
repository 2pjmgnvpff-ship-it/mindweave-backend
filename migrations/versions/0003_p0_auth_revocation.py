"""P0 auth revocation: users.tokens_valid_after and consumed_reauth_jtis (MW-005)

Revision ID: 0003_p0_auth_revocation
Revises: 0002_v16_card_meta_favorites
Create Date: 2026-12-18 16:50:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_p0_auth_revocation"
down_revision: str | None = "0002_v16_card_meta_favorites"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("tokens_valid_after", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "consumed_reauth_jtis",
        sa.Column("jti", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "consumed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("jti"),
    )
    op.create_index(
        op.f("ix_consumed_reauth_jtis_user_id"),
        "consumed_reauth_jtis",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_consumed_reauth_jtis_expires",
        "consumed_reauth_jtis",
        ["expires_at"],
        unique=False,
    )

    # Defense-in-depth RLS enforcement matching 0001_baseline (mindweave_system uses BYPASSRLS)
    op.execute('ALTER TABLE "consumed_reauth_jtis" ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE "consumed_reauth_jtis" FORCE ROW LEVEL SECURITY')
    op.execute(
        """
        CREATE POLICY tenant_isolation ON "consumed_reauth_jtis"
            USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)
            WITH CHECK (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)
        """
    )

    # Grant DML privileges to application/system roles when present (matching 0001_baseline)
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE consumed_reauth_jtis TO mindweave_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mindweave_system') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE consumed_reauth_jtis TO mindweave_system;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_index("ix_consumed_reauth_jtis_expires", table_name="consumed_reauth_jtis")
    op.drop_index(op.f("ix_consumed_reauth_jtis_user_id"), table_name="consumed_reauth_jtis")
    op.drop_table("consumed_reauth_jtis")
    op.drop_column("users", "tokens_valid_after")
