"""Who holds root economy authority in a guild.

Deliberately pure and dependency-free so the rule can be tested directly and
stated in one place rather than re-derived in every cog.

Per ECONOMY_SPEC.md:
- The guild owner is the root economy administrator and cannot be locked out.
- The application owner (`BOT_OWNER_IDS`) has emergency cross-guild access.
- Discord's general Administrator permission does not grant economy access on
  its own — delegation happens explicitly through role capability grants in
  `domain.permissions` / `db.permissions` (`Authority.DELEGATED`).

The distinction is preserved in the returned value rather than collapsed to a
boolean, so audit records show *why* someone was allowed to act.
"""

from __future__ import annotations

from enum import StrEnum


class Authority(StrEnum):
    """Why someone was allowed to act. Recorded on audit events."""

    GUILD_OWNER = "guild_owner"
    APP_OWNER = "app_owner"
    DELEGATED = "delegated"
    NONE = "none"


def authority_of(
    user_id: int,
    *,
    guild_owner_id: int | None,
    app_owner_ids: frozenset[int],
) -> Authority:
    """Classify a user's root standing in one guild.

    Checked most-specific first, so an application owner who also owns the
    server is recorded under `guild_owner` rather than support access.
    Role-based delegation (`Authority.DELEGATED`) is resolved against the
    database in `cogs._permissions.resolve_capability`.
    """
    if guild_owner_id is not None and user_id == guild_owner_id:
        return Authority.GUILD_OWNER
    if user_id in app_owner_ids:
        return Authority.APP_OWNER
    return Authority.NONE


def is_root_owner(
    user_id: int,
    *,
    guild_owner_id: int | None,
    app_owner_ids: frozenset[int],
) -> bool:
    """Whether a user has unconditional root economy authority in a guild."""
    return (
        authority_of(user_id, guild_owner_id=guild_owner_id, app_owner_ids=app_owner_ids)
        is not Authority.NONE
    )
