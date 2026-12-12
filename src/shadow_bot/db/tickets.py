"""Database operations for ticketing (v0.20.0)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, Interval, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db import logging as logging_db
from shadow_bot.db.logging import ensure_guild_settings
from shadow_bot.db.models import Ticket, TicketSettings, TicketType
from shadow_bot.domain.logging import PURGE_BATCH_SIZE
from shadow_bot.domain.tickets import (
    CLOSE_CLAIM_LEASE_SECONDS,
    MAX_ADDED_MEMBERS_PER_TICKET,
    RULE_NAMES,
    TicketCloseKind,
    TicketMemberLimitError,
    TicketRuleLayer,
    TicketStatus,
    ticket_retention_cutoff,
)


def rule_layer_from_settings(settings: TicketSettings | None) -> TicketRuleLayer:
    """Extract a ``TicketRuleLayer`` from a ``TicketSettings`` ORM row."""
    if settings is None:
        return TicketRuleLayer()
    return TicketRuleLayer(
        max_open_per_user=settings.max_open_per_user,
        opener_can_close=settings.opener_can_close,
        require_close_reason=settings.require_close_reason,
        inactivity_close_hours=settings.inactivity_close_hours,
        transcripts_enabled=settings.transcripts_enabled,
        transcript_channel_id=settings.transcript_channel_id,
        dm_transcript_to_opener=settings.dm_transcript_to_opener,
        welcome_message=settings.welcome_message,
    )


def rule_layer_from_type(ticket_type: TicketType) -> TicketRuleLayer:
    """Extract a ``TicketRuleLayer`` of overrides from a ``TicketType`` ORM row."""
    return TicketRuleLayer(
        max_open_per_user=ticket_type.max_open_per_user,
        opener_can_close=ticket_type.opener_can_close,
        require_close_reason=ticket_type.require_close_reason,
        inactivity_close_hours=ticket_type.inactivity_close_hours,
        transcripts_enabled=ticket_type.transcripts_enabled,
        transcript_channel_id=ticket_type.transcript_channel_id,
        dm_transcript_to_opener=ticket_type.dm_transcript_to_opener,
        welcome_message=ticket_type.welcome_message,
    )


# --- Guild settings ----------------------------------------------------------


async def get_ticket_settings(session: AsyncSession, guild_id: int) -> TicketSettings | None:
    return await session.get(TicketSettings, guild_id)


async def get_or_create_ticket_settings(
    session: AsyncSession, guild_id: int, *, lock: bool = False
) -> TicketSettings:
    """Fetch a guild's ticket settings, creating the default row on first use."""
    await ensure_guild_settings(session, guild_id)
    await session.execute(
        pg_insert(TicketSettings)
        .values(guild_id=guild_id)
        .on_conflict_do_nothing(index_elements=["guild_id"])
    )
    if lock:
        stmt = (
            select(TicketSettings)
            .where(TicketSettings.guild_id == guild_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await session.execute(stmt)).scalar_one()
    row = await session.get(TicketSettings, guild_id, populate_existing=True)
    assert row is not None
    return row


async def set_server_rule(
    session: AsyncSession,
    guild_id: int,
    rule_name: str,
    value: Any,
) -> tuple[TicketSettings, Any]:
    """Update one server-wide default rule. Returns ``(settings, old_value)``."""
    if rule_name not in RULE_NAMES:
        raise ValueError(f"Unknown ticket rule: {rule_name!r}")
    settings = await get_or_create_ticket_settings(session, guild_id, lock=True)
    old_value = getattr(settings, rule_name)
    setattr(settings, rule_name, value)
    return settings, old_value


async def set_panel_location(
    session: AsyncSession,
    guild_id: int,
    channel_id: int,
    message_ids: list[int],
) -> TicketSettings:
    settings = await get_or_create_ticket_settings(session, guild_id, lock=True)
    settings.panel_channel_id = channel_id
    settings.panel_message_ids = list(message_ids)
    return settings


async def set_setup_transcript_channel(
    session: AsyncSession,
    guild_id: int,
    channel_id: int | None,
) -> TicketSettings:
    settings = await get_or_create_ticket_settings(session, guild_id, lock=True)
    settings.setup_transcript_channel_id = channel_id
    return settings


async def mark_transcript_overwrites_dirty(session: AsyncSession, guild_id: int) -> bool:
    """Flag a guild's setup transcript channel for overwrite reconciliation."""
    res = await session.execute(
        update(TicketSettings)
        .where(TicketSettings.guild_id == guild_id)
        .values(
            transcript_overwrites_dirty=True,
            transcript_overwrites_version=TicketSettings.transcript_overwrites_version + 1,
        )
    )
    return bool(res.rowcount)


async def clear_transcript_overwrites_dirty(
    session: AsyncSession, guild_id: int, expected_version: int
) -> bool:
    """Clear ``transcript_overwrites_dirty`` only if no newer change bumped the version."""
    res = await session.execute(
        update(TicketSettings)
        .where(
            TicketSettings.guild_id == guild_id,
            TicketSettings.transcript_overwrites_version == expected_version,
        )
        .values(transcript_overwrites_dirty=False)
    )
    return bool(res.rowcount)


async def list_dirty_transcript_settings(session: AsyncSession) -> list[TicketSettings]:
    """Return guilds whose setup transcript channel needs overwrite reconciliation."""
    stmt = select(TicketSettings).where(
        TicketSettings.transcript_overwrites_dirty.is_(True),
        TicketSettings.setup_transcript_channel_id.is_not(None),
    )
    return list((await session.execute(stmt)).scalars().all())


# --- Ticket types ------------------------------------------------------------


async def create_ticket_type(
    session: AsyncSession,
    guild_id: int,
    *,
    key: str,
    label: str,
    emoji: str | None = None,
    description: str = "",
    parent_category_id: int | None = None,
    open_role_ids: list[int] | None = None,
    manage_role_ids: list[int] | None = None,
    enabled: bool = False,
) -> TicketType:
    await ensure_guild_settings(session, guild_id)
    row = TicketType(
        guild_id=guild_id,
        key=key,
        label=label,
        emoji=emoji,
        description=description,
        parent_category_id=parent_category_id,
        open_role_ids=list(open_role_ids or ()),
        manage_role_ids=list(manage_role_ids or ()),
        enabled=enabled,
    )
    session.add(row)
    await session.flush()
    return row


async def get_ticket_type(
    session: AsyncSession, type_id: uuid.UUID, *, lock: bool = False
) -> TicketType | None:
    if lock:
        stmt = (
            select(TicketType)
            .where(TicketType.id == type_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await session.execute(stmt)).scalar_one_or_none()
    return await session.get(TicketType, type_id)


async def get_ticket_type_by_key(
    session: AsyncSession, guild_id: int, key: str, *, lock: bool = False
) -> TicketType | None:
    stmt = select(TicketType).where(TicketType.guild_id == guild_id, TicketType.key == key)
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_ticket_types(
    session: AsyncSession, guild_id: int, *, enabled_only: bool = False
) -> list[TicketType]:
    stmt = select(TicketType).where(TicketType.guild_id == guild_id)
    if enabled_only:
        stmt = stmt.where(TicketType.enabled.is_(True))
    stmt = stmt.order_by(TicketType.created_at.asc(), TicketType.key.asc())
    return list((await session.execute(stmt)).scalars().all())


async def set_type_rule(
    session: AsyncSession,
    guild_id: int,
    key: str,
    rule_name: str,
    value: Any,
) -> tuple[TicketType | None, Any]:
    """Set or clear (``value=None``) a per-type rule override."""
    if rule_name not in RULE_NAMES:
        raise ValueError(f"Unknown ticket rule: {rule_name!r}")
    row = await get_ticket_type_by_key(session, guild_id, key, lock=True)
    if row is None:
        return None, None
    old_value = getattr(row, rule_name)
    setattr(row, rule_name, value)
    return row, old_value


async def update_type_roles(
    session: AsyncSession,
    guild_id: int,
    key: str,
    *,
    target: str,
    action: str,
    role_id: int | None = None,
) -> tuple[TicketType | None, list[int], list[int], bool]:
    """Mutate ``open_role_ids`` or ``manage_role_ids`` on a ticket type.

    Returns ``(row, old_ids, new_ids, auto_disabled)``. If clearing/removing
    manage roles leaves the list empty while enabled, ``enabled`` is automatically
    flipped to ``False`` to uphold the DB invariant.
    """
    if target not in {"open", "manage"}:
        raise ValueError(f"Invalid role target: {target!r}")
    if action not in {"add", "remove", "clear"}:
        raise ValueError(f"Invalid role action: {action!r}")

    row = await get_ticket_type_by_key(session, guild_id, key, lock=True)
    if row is None:
        return None, [], [], False

    attr = "open_role_ids" if target == "open" else "manage_role_ids"
    old_ids = list(getattr(row, attr) or [])
    new_ids = list(old_ids)

    if action == "clear":
        new_ids = []
    elif action == "add":
        if role_id is None:
            raise ValueError("role_id is required for 'add'")
        if role_id not in new_ids:
            new_ids.append(role_id)
    elif action == "remove":
        if role_id is None:
            raise ValueError("role_id is required for 'remove'")
        new_ids = [rid for rid in new_ids if rid != role_id]

    setattr(row, attr, new_ids)
    auto_disabled = False
    if target == "manage" and not new_ids and row.enabled:
        row.enabled = False
        auto_disabled = True

    if target == "manage" and old_ids != new_ids:
        await mark_type_tickets_overwrites_dirty(session, row.id)

    return row, old_ids, new_ids, auto_disabled


async def set_type_category(
    session: AsyncSession, guild_id: int, key: str, category_id: int | None
) -> tuple[TicketType | None, int | None]:
    row = await get_ticket_type_by_key(session, guild_id, key, lock=True)
    if row is None:
        return None, None
    old_cat = row.parent_category_id
    row.parent_category_id = category_id
    return row, old_cat


async def count_open_tickets_for_type(session: AsyncSession, type_id: uuid.UUID) -> int:
    count = (
        await session.execute(
            select(func.count(Ticket.id)).where(
                Ticket.type_id == type_id,
                Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)),
            )
        )
    ).scalar_one()
    return int(count)


async def delete_ticket_type(session: AsyncSession, guild_id: int, key: str) -> tuple[bool, str]:
    """Delete a ticket type if it has no tickets referencing it.

    Refuses with a clear message if open tickets exist (spec section 7) or if
    historical closed tickets still reference the type (FK ``RESTRICT``).
    """
    row = await get_ticket_type_by_key(session, guild_id, key, lock=True)
    if row is None:
        return False, f"Ticket type `{key}` not found."

    open_count = await count_open_tickets_for_type(session, row.id)
    if open_count > 0:
        return (
            False,
            f"Cannot delete ticket type `{key}` while it has {open_count} open ticket(s).",
        )

    try:
        async with session.begin_nested():
            await session.delete(row)
            await session.flush()
    except IntegrityError:
        return (
            False,
            f"Cannot delete ticket type `{key}` because closed tickets still reference it. "
            "Disable the type instead.",
        )

    return True, f"Deleted ticket type `{key}`."


# --- Ticket lifecycle & number allocation ------------------------------------


async def count_open_tickets_for_user(
    session: AsyncSession,
    guild_id: int,
    type_id: uuid.UUID,
    user_id: int,
) -> int:
    """Count open/closing tickets for ``user_id`` of ``type_id`` in ``guild_id``."""
    count = (
        await session.execute(
            select(func.count(Ticket.id)).where(
                Ticket.guild_id == guild_id,
                Ticket.type_id == type_id,
                Ticket.opener_user_id == user_id,
                Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)),
            )
        )
    ).scalar_one()
    return int(count)


async def allocate_ticket_number(session: AsyncSession, type_id: uuid.UUID) -> int:
    """Atomically increment and return ``ticket_types.next_number`` (Q1, section 5)."""
    result = await session.execute(
        update(TicketType)
        .where(TicketType.id == type_id)
        .values(next_number=TicketType.next_number + 1)
        .returning(TicketType.next_number)
    )
    number = result.scalar_one_or_none()
    if number is None:
        raise ValueError(f"TicketType {type_id} not found")
    return int(number)


async def insert_ticket(
    session: AsyncSession,
    *,
    guild_id: int,
    type_id: uuid.UUID,
    number: int,
    channel_id: int,
    opener_user_id: int,
    welcome_message_id: int | None = None,
) -> Ticket:
    row = Ticket(
        guild_id=guild_id,
        type_id=type_id,
        number=number,
        channel_id=channel_id,
        welcome_message_id=welcome_message_id,
        opener_user_id=opener_user_id,
        added_user_ids=[],
        status=TicketStatus.OPEN.value,
    )
    session.add(row)
    await session.flush()
    return row


async def allocate_and_create_ticket(
    session: AsyncSession,
    *,
    guild_id: int,
    type_id: uuid.UUID,
    channel_id: int,
    opener_user_id: int,
    welcome_message_id: int | None = None,
) -> Ticket:
    """Allocate the next per-type number and insert the ticket row in one transaction."""
    number = await allocate_ticket_number(session, type_id)
    return await insert_ticket(
        session,
        guild_id=guild_id,
        type_id=type_id,
        number=number,
        channel_id=channel_id,
        opener_user_id=opener_user_id,
        welcome_message_id=welcome_message_id,
    )


async def set_ticket_welcome_message_id(
    session: AsyncSession, ticket_id: uuid.UUID, message_id: int
) -> None:
    await session.execute(
        update(Ticket).where(Ticket.id == ticket_id).values(welcome_message_id=message_id)
    )


async def get_ticket(session: AsyncSession, ticket_id: uuid.UUID) -> Ticket | None:
    # populate_existing: fenced bulk UPDATEs with SQL expressions (array_append,
    # coalesce) expire the identity-map copy; reload eagerly so callers never
    # trigger a lazy refresh outside the async greenlet.
    return await session.get(Ticket, ticket_id, populate_existing=True)


async def get_ticket_by_channel(session: AsyncSession, channel_id: int) -> Ticket | None:
    return (
        await session.execute(select(Ticket).where(Ticket.channel_id == channel_id))
    ).scalar_one_or_none()


async def list_open_ticket_channel_ids(session: AsyncSession) -> set[int]:
    rows = (
        await session.execute(
            select(Ticket.channel_id).where(
                Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value))
            )
        )
    ).scalars()
    return {int(cid) for cid in rows}


async def list_all_ticket_channel_ids(session: AsyncSession) -> set[int]:
    """Return all known ticket channel IDs (open, closing, and closed)."""
    rows = (await session.execute(select(Ticket.channel_id))).scalars()
    return {int(cid) for cid in rows}


async def mark_type_tickets_overwrites_dirty(session: AsyncSession, type_id: uuid.UUID) -> int:
    """Mark all ``open`` and ``closing`` tickets of ``type_id`` dirty for overwrite sync."""
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.type_id == type_id,
            Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)),
        )
        .values(
            overwrites_dirty=True,
            overwrites_version=Ticket.overwrites_version + 1,
        )
    )
    return int(res.rowcount or 0)


async def clear_ticket_overwrites_dirty(
    session: AsyncSession, ticket_id: uuid.UUID, expected_version: int
) -> bool:
    """Clear ``overwrites_dirty`` only if ``overwrites_version`` still matches."""
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.overwrites_version == expected_version,
        )
        .values(overwrites_dirty=False)
    )
    return bool(res.rowcount)


async def list_open_tickets_for_type(session: AsyncSession, type_id: uuid.UUID) -> list[Ticket]:
    """Return all open and closing tickets of ``type_id`` (for overwrite reconciliation)."""
    stmt = (
        select(Ticket)
        .where(
            Ticket.type_id == type_id,
            Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)),
        )
        .order_by(Ticket.opened_at.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_open_tickets_by_opener(
    session: AsyncSession, guild_id: int, opener_user_id: int
) -> list[Ticket]:
    stmt = select(Ticket).where(
        Ticket.guild_id == guild_id,
        Ticket.opener_user_id == opener_user_id,
        Ticket.status == TicketStatus.OPEN.value,
    )
    return list((await session.execute(stmt)).scalars().all())


async def touch_ticket_activity(
    session: AsyncSession,
    channel_id: int,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Update ``last_activity_at`` and reset any inactivity warning on an open ticket."""
    when = now_utc or datetime.now(UTC)
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.channel_id == channel_id,
            Ticket.status == TicketStatus.OPEN.value,
        )
        .values(
            last_activity_at=func.greatest(Ticket.last_activity_at, when),
            inactivity_warned_at=None,
        )
    )
    return bool(res.rowcount)


async def mark_inactivity_warned(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    *,
    now_utc: datetime | None = None,
    last_activity_cutoff: datetime | None = None,
) -> bool:
    when = now_utc or datetime.now(UTC)
    conditions = [
        Ticket.id == ticket_id,
        Ticket.status == TicketStatus.OPEN.value,
        Ticket.inactivity_warned_at.is_(None),
    ]
    if last_activity_cutoff is not None:
        conditions.append(Ticket.last_activity_at <= last_activity_cutoff)
    res = await session.execute(update(Ticket).where(*conditions).values(inactivity_warned_at=when))
    return bool(res.rowcount)


async def transition_open_to_closing(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    *,
    closed_by_user_id: int | None,
    close_reason: str | None,
    close_kind: str = TicketCloseKind.MANUAL.value,
    lease_seconds: int = CLOSE_CLAIM_LEASE_SECONDS,
    last_activity_cutoff: datetime | None = None,
    transcript_required: bool | None = None,
) -> Ticket | None:
    """Atomically transition ``open -> closing`` under a row lock and claim a fresh token.

    Takes the same ``SELECT ... FOR UPDATE`` lock as member add/remove so they serialize.
    Marks ``overwrites_dirty=True`` and bumps ``overwrites_version``.
    Returns the fresh ``Ticket`` row for the winning caller, or ``None`` if not eligible.
    """
    lock_stmt = select(Ticket).where(Ticket.id == ticket_id).with_for_update()
    locked = (await session.execute(lock_stmt)).scalar_one_or_none()
    if locked is None or locked.status != TicketStatus.OPEN.value:
        return None
    if last_activity_cutoff is not None and locked.last_activity_at > last_activity_cutoff:
        return None

    if locked.transcript_required is True:
        transcript_required = True

    token = uuid.uuid4()
    stmt = (
        update(Ticket)
        .where(Ticket.id == ticket_id, Ticket.status == TicketStatus.OPEN.value)
        .values(
            status=TicketStatus.CLOSING.value,
            closed_by_user_id=closed_by_user_id,
            close_reason=close_reason,
            close_kind=close_kind,
            transcript_required=transcript_required,
            close_claim_token=token,
            close_claimed_until=func.now() + cast(timedelta(seconds=lease_seconds), Interval),
            overwrites_dirty=True,
            overwrites_version=Ticket.overwrites_version + 1,
        )
        .returning(Ticket)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def claim_closing_ticket(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    *,
    lease_seconds: int = CLOSE_CLAIM_LEASE_SECONDS,
) -> Ticket | None:
    """Atomically acquire a fresh fenced close claim on a ``closing`` ticket.

    Succeeds only if the ticket is still ``closing`` and has no live lease.
    Returns the full fresh ``Ticket`` row, or ``None`` if already claimed.
    """
    token = uuid.uuid4()
    stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            or_(
                Ticket.close_claimed_until.is_(None),
                Ticket.close_claimed_until < func.now(),
            ),
        )
        .values(
            close_claim_token=token,
            close_claimed_until=func.now() + cast(timedelta(seconds=lease_seconds), Interval),
        )
        .returning(Ticket)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def renew_closing_ticket_claim(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID | None,
    *,
    lease_seconds: int = CLOSE_CLAIM_LEASE_SECONDS,
) -> Ticket | None:
    """Verify fencing token and extend this worker's close lease before a side effect."""
    if claim_token is None:
        return None
    stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
            Ticket.close_claimed_until.is_not(None),
            Ticket.close_claimed_until > func.now(),
        )
        .values(
            close_claimed_until=func.now() + cast(timedelta(seconds=lease_seconds), Interval),
        )
        .returning(Ticket)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def release_closing_ticket_claim(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID | None,
) -> bool:
    """Clear a worker's close lease so a retryable failure can be retried on the next tick."""
    if claim_token is None:
        return False
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
        )
        .values(close_claimed_until=None, close_claim_token=None)
    )
    return bool(res.rowcount)


async def append_transcript_message_id(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
    message_id: int,
    *,
    channel_id: int | None = None,
) -> bool:
    """Append one sent transcript batch message ID (fenced by ``claim_token``)."""
    values: dict[str, Any] = {
        "transcript_message_ids": func.array_append(
            Ticket.transcript_message_ids, cast(message_id, BigInteger)
        )
    }
    if channel_id is not None:
        values["transcript_channel_id_used"] = func.coalesce(
            Ticket.transcript_channel_id_used, cast(channel_id, BigInteger)
        )
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
        )
        .values(**values)
    )
    return bool(res.rowcount)


async def remove_transcript_message_id(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
    message_id: int,
) -> bool:
    """Remove one deleted/NotFound partial transcript message ID (fenced)."""
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
            Ticket.transcript_complete.is_(False),
        )
        .values(
            transcript_message_ids=func.array_remove(
                Ticket.transcript_message_ids, cast(message_id, BigInteger)
            )
        )
    )
    return bool(res.rowcount)


async def clear_transcript_message_ids(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
) -> bool:
    """Clear leftover partial transcript message IDs and used channel before re-uploading."""
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
            Ticket.transcript_complete.is_(False),
        )
        .values(transcript_message_ids=[], transcript_channel_id_used=None)
    )
    return bool(res.rowcount)


async def mark_transcript_complete(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
    transcript_message_url: str,
    *,
    last_message_id: int | None = None,
    channel_id: int | None = None,
) -> bool:
    """Mark transcript upload complete and persist its URL in one fenced update."""
    values: dict[str, Any] = {
        "transcript_complete": True,
        "transcript_message_url": transcript_message_url,
    }
    if last_message_id is not None:
        values["transcript_message_ids"] = func.array_append(
            Ticket.transcript_message_ids, cast(last_message_id, BigInteger)
        )
    if channel_id is not None:
        values["transcript_channel_id_used"] = func.coalesce(
            Ticket.transcript_channel_id_used, cast(channel_id, BigInteger)
        )
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
        )
        .values(**values)
    )
    return bool(res.rowcount)


async def record_close_audit_once(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
    *,
    guild_id: int,
    event_type: str,
    actor_user_id: int | None,
    subject_user_id: int | None,
    details: dict[str, Any],
    audited_at: datetime | None = None,
) -> bool:
    """Write the close audit event and set ``close_audited_at`` atomically, at most once."""
    when = audited_at or datetime.now(UTC)
    res = await session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
            Ticket.close_audited_at.is_(None),
        )
        .values(close_audited_at=when)
    )
    if not res.rowcount:
        return False
    await logging_db.record_bot_audit_event(
        session,
        guild_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        subject_user_id=subject_user_id,
        details=details,
    )
    return True


async def revert_closing_to_open(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    claim_token: uuid.UUID,
) -> Ticket | None:
    """Fenced rollback from ``closing`` back to ``open``, marking overwrites dirty.

    Never reopens a ticket the caller does not own, or whose transcript/audit completed.
    """
    stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == TicketStatus.CLOSING.value,
            Ticket.close_claim_token == claim_token,
            Ticket.transcript_complete.is_(False),
            Ticket.close_audited_at.is_(None),
        )
        .values(
            status=TicketStatus.OPEN.value,
            closed_by_user_id=None,
            close_reason=None,
            close_kind=None,
            close_claim_token=None,
            close_claimed_until=None,
            # transcript_required is sticky: once a close began with transcripts
            # required, a later close of this ticket still requires one.
            # Keep the partial-upload location while partial message ids remain,
            # so a later close cleans them up in the right channel.
            transcript_channel_id_used=case(
                (
                    func.cardinality(Ticket.transcript_message_ids) > 0,
                    Ticket.transcript_channel_id_used,
                ),
                else_=None,
            ),
            overwrites_dirty=True,
            overwrites_version=Ticket.overwrites_version + 1,
        )
        .returning(Ticket)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def mark_ticket_closed(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    *,
    claim_token: uuid.UUID | None = None,
    closed_at: datetime | None = None,
    closed_by_user_id: int | None = None,
    close_reason: str | None = None,
    close_kind: str | None = None,
    transcript_message_url: str | None = None,
    only_if_open: bool = False,
) -> Ticket | None:
    """Mark an ``open`` or ``closing`` ticket as ``closed`` (fenced when ``claim_token`` given)."""
    when = closed_at or datetime.now(UTC)
    values: dict[str, Any] = {
        "status": TicketStatus.CLOSED.value,
        "closed_at": when,
        "close_claim_token": None,
        "close_claimed_until": None,
        "overwrites_dirty": False,
    }
    if closed_by_user_id is not None:
        values["closed_by_user_id"] = closed_by_user_id
    if close_reason is not None:
        values["close_reason"] = close_reason
    if close_kind is not None:
        values["close_kind"] = close_kind
    if transcript_message_url is not None:
        values["transcript_message_url"] = transcript_message_url

    conditions = [Ticket.id == ticket_id]
    if claim_token is not None:
        conditions.append(Ticket.status == TicketStatus.CLOSING.value)
        conditions.append(Ticket.close_claim_token == claim_token)
    elif only_if_open:
        conditions.append(Ticket.status == TicketStatus.OPEN.value)
        conditions.append(Ticket.transcript_complete.is_(False))
        values.setdefault("close_kind", TicketCloseKind.CHANNEL_MISSING.value)
        values.setdefault("close_audited_at", when)
    else:
        conditions.append(Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)))

    stmt = (
        update(Ticket)
        .where(*conditions)
        .values(**values)
        .returning(Ticket)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def add_ticket_member(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    user_id: int,
    *,
    max_added: int = MAX_ADDED_MEMBERS_PER_TICKET,
) -> tuple[Ticket | None, bool]:
    stmt = (
        select(Ticket)
        .where(Ticket.id == ticket_id, Ticket.status == TicketStatus.OPEN.value)
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None, False
    current = list(row.added_user_ids or [])
    if user_id in current:
        return row, False
    if len(current) >= max_added:
        raise TicketMemberLimitError(f"A ticket can have at most {max_added} added members.")
    current.append(user_id)
    row.added_user_ids = current
    row.overwrites_dirty = True
    row.overwrites_version = int(row.overwrites_version or 0) + 1
    return row, True


async def remove_ticket_member(
    session: AsyncSession, ticket_id: uuid.UUID, user_id: int
) -> tuple[Ticket | None, bool]:
    stmt = (
        select(Ticket)
        .where(Ticket.id == ticket_id, Ticket.status == TicketStatus.OPEN.value)
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None, False
    current = list(row.added_user_ids or [])
    if user_id not in current:
        return row, False
    row.added_user_ids = [uid for uid in current if uid != user_id]
    row.overwrites_dirty = True
    row.overwrites_version = int(row.overwrites_version or 0) + 1
    return row, True


async def list_active_tickets_with_types(
    session: AsyncSession,
) -> list[tuple[Ticket, TicketType, TicketSettings | None]]:
    """Return all ``open`` and ``closing`` tickets paired with their type and guild settings."""
    stmt = (
        select(Ticket, TicketType, TicketSettings)
        .join(TicketType, Ticket.type_id == TicketType.id)
        .outerjoin(TicketSettings, Ticket.guild_id == TicketSettings.guild_id)
        .where(Ticket.status.in_((TicketStatus.OPEN.value, TicketStatus.CLOSING.value)))
        .order_by(Ticket.opened_at.asc())
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], row[1], row[2]) for row in rows]


# --- Retention & member-leave anonymization (spec section 5.4) ---------------


async def anonymize_closed_tickets_for_member(
    session: AsyncSession, guild_id: int, user_id: int
) -> int:
    """Null user IDs on **closed** tickets for a member who left ``guild_id``.

    Open and closing tickets are intentionally untouched (Q7: open tickets stay
    open until managers finish up and close them).
    """
    r1 = await session.execute(
        update(Ticket)
        .where(
            Ticket.guild_id == guild_id,
            Ticket.status == TicketStatus.CLOSED.value,
            Ticket.opener_user_id == user_id,
        )
        .values(opener_user_id=None)
    )
    r2 = await session.execute(
        update(Ticket)
        .where(
            Ticket.guild_id == guild_id,
            Ticket.status == TicketStatus.CLOSED.value,
            Ticket.closed_by_user_id == user_id,
        )
        .values(closed_by_user_id=None)
    )
    r3 = await session.execute(
        update(Ticket)
        .where(
            Ticket.guild_id == guild_id,
            Ticket.status == TicketStatus.CLOSED.value,
            Ticket.added_user_ids.any(user_id),
        )
        .values(added_user_ids=func.array_remove(Ticket.added_user_ids, cast(user_id, BigInteger)))
    )
    return int((r1.rowcount or 0) + (r2.rowcount or 0) + (r3.rowcount or 0))


async def purge_expired_closed_tickets(
    session: AsyncSession,
    *,
    now_utc: datetime | None = None,
    batch_size: int = PURGE_BATCH_SIZE,
) -> int:
    """Delete up to ``batch_size`` closed tickets older than 365 days."""
    cutoff = ticket_retention_cutoff(now_utc or datetime.now(UTC))
    expired_ids = (
        select(Ticket.id)
        .where(
            Ticket.status == TicketStatus.CLOSED.value,
            Ticket.closed_at.is_not(None),
            Ticket.closed_at < cutoff,
        )
        .limit(batch_size)
    )
    res = await session.execute(delete(Ticket).where(Ticket.id.in_(expired_ids)))
    return int(res.rowcount or 0)
