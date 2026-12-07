"""Shared capability resolution for cogs.

Leading underscore: not a cog, so `tests/test_extensions.py` skips this module.
Centralizes root-owner checks (`Authority.GUILD_OWNER` / `Authority.APP_OWNER`)
and database-backed role capability resolution (`Authority.DELEGATED`) so every
cog enforces ECONOMY_SPEC.md identically.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from shadow_bot.db import permissions as permissions_db
from shadow_bot.domain.authority import Authority, authority_of
from shadow_bot.domain.permissions import (
    DENIED_GRANT,
    UNLIMITED_GRANT,
    Capability,
    EffectiveGrant,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot


def member_role_ids(user: object) -> list[int]:
    """Safely read Discord role IDs from a Member (empty list for plain Users)."""
    roles = getattr(user, "roles", None)
    if not roles:
        return []
    return [role.id for role in roles if getattr(role, "id", None) is not None]


async def resolve_capability(
    bot: EconomyBot,
    interaction: discord.Interaction,
    capability: Capability,
) -> tuple[Authority, EffectiveGrant]:
    """Resolve a caller's standing and effective grant for ``capability``.

    Root owners (`guild_owner`, `app_owner`) always receive `UNLIMITED_GRANT`
    without hitting the database, guaranteeing the guild owner can never be
    locked out. All other members are checked against `economy_role_permissions`.
    """
    standing = authority_of(
        interaction.user.id,
        guild_owner_id=interaction.guild.owner_id if interaction.guild else None,
        app_owner_ids=bot.settings.bot_owner_ids,
    )
    if standing is not Authority.NONE:
        return standing, UNLIMITED_GRANT

    if interaction.guild_id is None:
        return Authority.NONE, DENIED_GRANT

    role_ids = member_role_ids(interaction.user)
    if not role_ids:
        return Authority.NONE, DENIED_GRANT

    async with bot.database.sessions() as session:
        grant = await permissions_db.effective_grant_for_roles(
            session, interaction.guild_id, role_ids, capability
        )
    if grant.allowed:
        return Authority.DELEGATED, grant
    return Authority.NONE, DENIED_GRANT
