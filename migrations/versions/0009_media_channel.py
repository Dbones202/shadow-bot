"""Add media_channel_id to guild_settings.

Revision ID: 0009_media_channel
Revises: 0008_media_issue_reports
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_media_channel"
down_revision = "0008_media_issue_reports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("guild_settings", sa.Column("media_channel_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("guild_settings", "media_channel_id")
