"""Add guild_log_settings, server_log_events, and audit_events outbox/user-id columns.

Revision ID: 0010_audit_logging
Revises: 0009_media_channel
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_audit_logging"
down_revision = "0009_media_channel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guild_log_settings",
        sa.Column(
            "guild_id",
            sa.BigInteger(),
            sa.ForeignKey("guild_settings.guild_id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "enabled_categories",
            postgresql.ARRAY(sa.String(32)),
            nullable=False,
            server_default=sa.text("ARRAY['bot_actions','members','moderation']::varchar[]"),
        ),
        sa.Column(
            "category_channels",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "message_content_mode",
            sa.String(16),
            nullable=False,
            server_default="database",
        ),
        sa.Column(
            "ignored_channel_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
        sa.Column("media_log_channel_id", sa.BigInteger(), nullable=True),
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
        sa.CheckConstraint(
            "message_content_mode IN ('channel', 'database')",
            name="ck_guild_log_settings_content_mode",
        ),
    )

    op.create_table(
        "server_log_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "guild_id",
            sa.BigInteger(),
            sa.ForeignKey("guild_settings.guild_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("event_type", sa.String(50), nullable=False),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=True),
        sa.Column("subject_user_id", sa.BigInteger(), nullable=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_server_log_events_guild_id", "server_log_events", ["guild_id"])
    op.create_index("ix_server_log_events_category", "server_log_events", ["category"])
    op.create_index("ix_server_log_events_event_type", "server_log_events", ["event_type"])
    op.create_index(
        "ix_server_log_events_subject_user_id", "server_log_events", ["subject_user_id"]
    )
    op.create_index("ix_server_log_events_created_at", "server_log_events", ["created_at"])
    op.create_index(
        "ix_server_log_events_guild_created", "server_log_events", ["guild_id", "created_at"]
    )

    op.add_column("audit_events", sa.Column("actor_user_id", sa.BigInteger(), nullable=True))
    op.add_column("audit_events", sa.Column("subject_user_id", sa.BigInteger(), nullable=True))
    op.add_column("audit_events", sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "audit_events",
        sa.Column("outbox_claimed_until", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_index("ix_audit_events_actor_user_id", "audit_events", ["actor_user_id"])
    op.create_index("ix_audit_events_subject_user_id", "audit_events", ["subject_user_id"])
    op.create_index(
        "ix_audit_events_unposted",
        "audit_events",
        ["guild_id", "created_at"],
        postgresql_where=sa.text("posted_at IS NULL"),
    )

    # Backfill actor/subject user IDs from economy_accounts and mark existing
    # audit history as already posted so the outbox does not flood channels.
    op.execute(
        sa.text(
            "UPDATE audit_events AS ae "
            "SET actor_user_id = ea.user_id "
            "FROM economy_accounts AS ea "
            "WHERE ae.actor_account_id = ea.id AND ae.actor_user_id IS NULL"
        )
    )
    op.execute(
        sa.text(
            "UPDATE audit_events AS ae "
            "SET subject_user_id = ea.user_id "
            "FROM economy_accounts AS ea "
            "WHERE ae.subject_account_id = ea.id AND ae.subject_user_id IS NULL"
        )
    )
    op.execute(sa.text("UPDATE audit_events SET posted_at = now() WHERE posted_at IS NULL"))


def downgrade() -> None:
    op.drop_index("ix_audit_events_unposted", table_name="audit_events")
    op.drop_index("ix_audit_events_subject_user_id", table_name="audit_events")
    op.drop_index("ix_audit_events_actor_user_id", table_name="audit_events")
    op.drop_column("audit_events", "outbox_claimed_until")
    op.drop_column("audit_events", "posted_at")
    op.drop_column("audit_events", "subject_user_id")
    op.drop_column("audit_events", "actor_user_id")

    op.drop_index("ix_server_log_events_guild_created", table_name="server_log_events")
    op.drop_index("ix_server_log_events_created_at", table_name="server_log_events")
    op.drop_index("ix_server_log_events_subject_user_id", table_name="server_log_events")
    op.drop_index("ix_server_log_events_event_type", table_name="server_log_events")
    op.drop_index("ix_server_log_events_category", table_name="server_log_events")
    op.drop_index("ix_server_log_events_guild_id", table_name="server_log_events")
    op.drop_table("server_log_events")

    op.drop_table("guild_log_settings")
