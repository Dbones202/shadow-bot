"""Per-guild narration overrides — the ``flavor_texts`` table.

Supports both reading overrides for `NarrationLibrary` and managing them via
`/flavor add|list|remove|reset`.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db.models import FlavorText
from shadow_bot.domain.narration import NarrationError


class DuplicateFlavorError(NarrationError):
    """Raised when a guild tries to add an identical narration line twice."""


async def flavor_overrides(
    session: AsyncSession, guild_id: int
) -> dict[tuple[str, str], list[str]]:
    """This guild's narration lines, grouped by ``(category, outcome)``.

    Layered over the bot's narration defaults by `NarrationLibrary` — a guild
    that has written nothing here gets the shipped or `EVENTS_DIR` defaults.
    """
    rows = (
        (
            await session.execute(
                select(FlavorText)
                .where(FlavorText.guild_id == guild_id)
                .order_by(FlavorText.activity_key, FlavorText.outcome, FlavorText.id)
            )
        )
        .scalars()
        .all()
    )
    overrides: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        overrides.setdefault((row.activity_key.lower(), row.outcome.lower()), []).append(row.text)
    return overrides


async def count_flavor_by_section(
    session: AsyncSession, guild_id: int
) -> dict[tuple[str, str], int]:
    """Return custom line counts keyed by ``(category, outcome)`` for one guild."""
    stmt = (
        select(
            func.lower(FlavorText.activity_key),
            func.lower(FlavorText.outcome),
            func.count(),
        )
        .where(FlavorText.guild_id == guild_id)
        .group_by(func.lower(FlavorText.activity_key), func.lower(FlavorText.outcome))
    )
    rows = (await session.execute(stmt)).all()
    return {(cat, out): int(count) for cat, out, count in rows}


async def list_flavor_lines(
    session: AsyncSession,
    guild_id: int,
    *,
    category: str | None = None,
    outcome: str | None = None,
) -> list[FlavorText]:
    """List custom narration rows for a guild, optionally filtered by section."""
    filters = [FlavorText.guild_id == guild_id]
    if category:
        filters.append(func.lower(FlavorText.activity_key) == category.lower())
    if outcome:
        filters.append(func.lower(FlavorText.outcome) == outcome.lower())
    stmt = (
        select(FlavorText)
        .where(*filters)
        .order_by(FlavorText.activity_key, FlavorText.outcome, FlavorText.id)
    )
    return list((await session.execute(stmt)).scalars().all())


async def add_flavor_line(
    session: AsyncSession,
    guild_id: int,
    *,
    category: str,
    outcome: str,
    text: str,
) -> FlavorText:
    """Insert a custom narration line for a guild, rejecting exact duplicates."""
    cat, out = category.lower(), outcome.lower()
    existing = (
        await session.execute(
            select(FlavorText.id).where(
                FlavorText.guild_id == guild_id,
                func.lower(FlavorText.activity_key) == cat,
                func.lower(FlavorText.outcome) == out,
                func.lower(FlavorText.text) == text.lower(),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise DuplicateFlavorError(f"That exact line already exists in `{cat}.{out}`.")

    row = FlavorText(
        id=uuid.uuid4(),
        guild_id=guild_id,
        activity_key=cat,
        outcome=out,
        text=text,
    )
    session.add(row)
    return row


async def remove_flavor_line(
    session: AsyncSession, guild_id: int, *, line_id: uuid.UUID
) -> FlavorText | None:
    """Delete one custom narration line belonging to ``guild_id``."""
    row = (
        await session.execute(
            select(FlavorText).where(FlavorText.guild_id == guild_id, FlavorText.id == line_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    await session.delete(row)
    return row


async def find_flavor_line_by_prefix(
    session: AsyncSession, guild_id: int, *, prefix: str
) -> list[FlavorText]:
    """Match a full UUID or unique short hex prefix among a guild's lines."""
    needle = prefix.strip().lower().replace("-", "")
    if not needle:
        return []
    try:
        exact = uuid.UUID(prefix.strip())
    except ValueError:
        exact = None

    if exact is not None:
        row = (
            await session.execute(
                select(FlavorText).where(FlavorText.guild_id == guild_id, FlavorText.id == exact)
            )
        ).scalar_one_or_none()
        return [row] if row is not None else []

    rows = await list_flavor_lines(session, guild_id)
    return [row for row in rows if row.id.hex.startswith(needle)]


async def clear_flavor_section(
    session: AsyncSession,
    guild_id: int,
    *,
    category: str,
    outcome: str,
) -> int:
    """Remove all custom lines for one ``(category, outcome)`` so defaults resume."""
    cat, out = category.lower(), outcome.lower()
    result = await session.execute(
        delete(FlavorText).where(
            FlavorText.guild_id == guild_id,
            func.lower(FlavorText.activity_key) == cat,
            func.lower(FlavorText.outcome) == out,
        )
    )
    return int(result.rowcount or 0)
