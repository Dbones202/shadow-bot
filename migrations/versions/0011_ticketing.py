"""Add ticketing tables: ticket_settings, ticket_types, and tickets.

Revision ID: 0011_ticketing
Revises: 0010_audit_logging
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_ticketing"
down_revision = "0010_audit_logging"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ticket_settings",
        sa.Column(
            "guild_id",
            sa.BigInteger(),
            sa.ForeignKey("guild_settings.guild_id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("max_open_per_user", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("opener_can_close", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "require_close_reason", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("inactivity_close_hours", sa.Integer(), nullable=True),
        sa.Column(
            "transcripts_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("transcript_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("setup_transcript_channel_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "dm_transcript_to_opener",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("welcome_message", sa.String(1000), nullable=True),
        sa.Column("panel_channel_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "panel_message_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column(
            "transcript_overwrites_dirty",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "transcript_overwrites_version",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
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
        sa.CheckConstraint("max_open_per_user >= 0", name="ck_ticket_settings_max_open_nonneg"),
        sa.CheckConstraint(
            "inactivity_close_hours IS NULL OR inactivity_close_hours > 0",
            name="ck_ticket_settings_inactivity_positive",
        ),
    )

    op.create_table(
        "ticket_types",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "guild_id",
            sa.BigInteger(),
            sa.ForeignKey("guild_settings.guild_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.String(20), nullable=False),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("emoji", sa.String(64), nullable=True),
        sa.Column("description", sa.String(200), nullable=False, server_default=""),
        sa.Column("parent_category_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "open_role_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column(
            "manage_role_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column("next_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("max_open_per_user", sa.Integer(), nullable=True),
        sa.Column("opener_can_close", sa.Boolean(), nullable=True),
        sa.Column("require_close_reason", sa.Boolean(), nullable=True),
        sa.Column("inactivity_close_hours", sa.Integer(), nullable=True),
        sa.Column("transcripts_enabled", sa.Boolean(), nullable=True),
        sa.Column("transcript_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("setup_transcript_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("dm_transcript_to_opener", sa.Boolean(), nullable=True),
        sa.Column("welcome_message", sa.String(1000), nullable=True),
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
        sa.UniqueConstraint("guild_id", "key", name="uq_ticket_types_guild_key"),
        sa.CheckConstraint("next_number >= 0", name="ck_ticket_types_next_number_nonneg"),
        sa.CheckConstraint(
            "NOT enabled OR cardinality(manage_role_ids) > 0",
            name="ck_ticket_types_enabled_has_managers",
        ),
        sa.CheckConstraint(
            "max_open_per_user IS NULL OR max_open_per_user >= 0",
            name="ck_ticket_types_max_open_nonneg",
        ),
        sa.CheckConstraint(
            "inactivity_close_hours IS NULL OR inactivity_close_hours >= 0",
            name="ck_ticket_types_inactivity_nonneg",
        ),
    )
    op.create_index("ix_ticket_types_guild_id", "ticket_types", ["guild_id"])

    op.create_table(
        "tickets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "guild_id",
            sa.BigInteger(),
            sa.ForeignKey("guild_settings.guild_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "type_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ticket_types.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("welcome_message_id", sa.BigInteger(), nullable=True),
        sa.Column("opener_user_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "added_user_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("inactivity_warned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        sa.Column("close_kind", sa.String(24), nullable=True),
        sa.Column("transcript_message_url", sa.String(512), nullable=True),
        sa.Column("transcript_channel_id_used", sa.BigInteger(), nullable=True),
        sa.Column(
            "transcript_message_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column(
            "transcript_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("transcript_required", sa.Boolean(), nullable=True),
        sa.Column("close_audited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_claim_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("close_claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "overwrites_dirty",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "overwrites_version",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.UniqueConstraint("type_id", "number", name="uq_tickets_type_number"),
        sa.CheckConstraint("number > 0", name="ck_tickets_number_positive"),
        sa.CheckConstraint(
            "status IN ('open', 'closing', 'closed')",
            name="ck_tickets_status_valid",
        ),
        sa.CheckConstraint(
            "close_kind IS NULL OR close_kind IN ('manual', 'auto_inactive', 'channel_missing')",
            name="ck_tickets_close_kind_valid",
        ),
    )
    op.create_index("ix_tickets_guild_id", "tickets", ["guild_id"])
    op.create_index("ix_tickets_type_id", "tickets", ["type_id"])
    op.create_index("ix_tickets_guild_status", "tickets", ["guild_id", "status"])
    op.create_index(
        "ix_tickets_closed_at",
        "tickets",
        ["closed_at"],
        postgresql_where=sa.text("status = 'closed'"),
    )
    op.create_index(
        "ix_tickets_open_opener",
        "tickets",
        ["guild_id", "type_id", "opener_user_id"],
        postgresql_where=sa.text("status IN ('open', 'closing')"),
    )


def downgrade() -> None:
    op.drop_index("ix_tickets_open_opener", table_name="tickets")
    op.drop_index("ix_tickets_closed_at", table_name="tickets")
    op.drop_index("ix_tickets_guild_status", table_name="tickets")
    op.drop_index("ix_tickets_type_id", table_name="tickets")
    op.drop_index("ix_tickets_guild_id", table_name="tickets")
    op.drop_table("tickets")

    op.drop_index("ix_ticket_types_guild_id", table_name="ticket_types")
    op.drop_table("ticket_types")

    op.drop_table("ticket_settings")
