"""Database operations for audit & server-event logging (v0.19.0)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Interval,
    and_,
    case,
    cast,
    delete,
    func,
    literal,
    null,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shadow_bot.db.economy import find_account
from shadow_bot.db.models import (
    AuditEvent,
    EconomyAccount,
    GuildLogSettings,
    GuildSettings,
    ServerLogEvent,
)
from shadow_bot.domain.logging import (
    DEFAULT_ENABLED_CATEGORY_VALUES,
    OUTBOX_BATCH_SIZE,
    PURGE_BATCH_SIZE,
    LogCategory,
    MessageContentMode,
    UnifiedAuditEntry,
    retention_cutoffs,
)


async def ensure_guild_settings(session: AsyncSession, guild_id: int) -> None:
    """Ensure a ``guild_settings`` parent row exists without enabling economy."""
    await session.execute(
        pg_insert(GuildSettings)
        .values(guild_id=guild_id)
        .on_conflict_do_nothing(index_elements=["guild_id"])
    )


async def get_log_settings(session: AsyncSession, guild_id: int) -> GuildLogSettings | None:
    return await session.get(GuildLogSettings, guild_id)


async def get_or_create_log_settings(
    session: AsyncSession, guild_id: int, *, lock: bool = False
) -> GuildLogSettings:
    """Fetch a guild's logging settings, creating the default row on first use.

    When ``lock=True``, acquires a ``SELECT ... FOR UPDATE`` row lock so concurrent
    read-modify-write setters serialize without losing updates.
    """
    await ensure_guild_settings(session, guild_id)
    await session.execute(
        pg_insert(GuildLogSettings)
        .values(
            guild_id=guild_id,
            enabled_categories=list(DEFAULT_ENABLED_CATEGORY_VALUES),
            category_channels={},
            message_content_mode=MessageContentMode.DATABASE.value,
            ignored_channel_ids=[],
        )
        .on_conflict_do_nothing(index_elements=["guild_id"])
    )
    if lock:
        stmt = (
            select(GuildLogSettings)
            .where(GuildLogSettings.guild_id == guild_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await session.execute(stmt)).scalar_one()
    row = await session.get(GuildLogSettings, guild_id, populate_existing=True)
    assert row is not None
    return row


async def get_media_log_channel_id(session: AsyncSession, guild_id: int) -> int | None:
    """Return the per-guild media log channel ID if set (D5)."""
    return (
        await session.execute(
            select(GuildLogSettings.media_log_channel_id).where(
                GuildLogSettings.guild_id == guild_id
            )
        )
    ).scalar_one_or_none()


async def set_category_enabled(
    session: AsyncSession,
    guild_id: int,
    category: LogCategory,
    *,
    enabled: bool,
) -> tuple[GuildLogSettings, bool]:
    """Enable or disable a logging category. Returns ``(settings, changed)``."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    current = list(settings.enabled_categories or [])
    cat_val = category.value
    if enabled:
        if cat_val in current:
            return settings, False
        current.append(cat_val)
    else:
        if cat_val not in current:
            return settings, False
        current = [c for c in current if c != cat_val]
    settings.enabled_categories = current
    return settings, True


async def set_category_channel(
    session: AsyncSession,
    guild_id: int,
    category: LogCategory,
    channel_id: int | None,
) -> tuple[GuildLogSettings, int | None]:
    """Set or clear a category's log channel. Returns ``(settings, previous_channel_id)``."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    channels = dict(settings.category_channels or {})
    previous = channels.get(category.value)
    if channel_id is None:
        channels.pop(category.value, None)
    else:
        channels[category.value] = channel_id
    settings.category_channels = channels
    return settings, int(previous) if previous is not None else None


async def route_enabled_categories_to_channel(
    session: AsyncSession,
    guild_id: int,
    channel_id: int,
) -> tuple[GuildLogSettings, dict[str, int]]:
    """Route all currently enabled categories to ``channel_id`` (for `/logging setup`)."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    previous = {k: int(v) for k, v in (settings.category_channels or {}).items()}
    channels = dict(previous)
    for cat in settings.enabled_categories or []:
        channels[cat] = channel_id
    settings.category_channels = channels
    return settings, previous


async def set_content_mode(
    session: AsyncSession,
    guild_id: int,
    mode: MessageContentMode,
) -> tuple[GuildLogSettings, str]:
    """Update the guild's message content mode (D2). Returns ``(settings, previous_mode)``."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    previous = settings.message_content_mode
    settings.message_content_mode = mode.value
    return settings, previous


async def add_ignored_channel(
    session: AsyncSession,
    guild_id: int,
    channel_id: int,
) -> tuple[GuildLogSettings, bool]:
    """Add ``channel_id`` to the guild's ignored channels list."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    current = list(settings.ignored_channel_ids or [])
    if channel_id in current:
        return settings, False
    current.append(channel_id)
    settings.ignored_channel_ids = current
    return settings, True


async def remove_ignored_channel(
    session: AsyncSession,
    guild_id: int,
    channel_id: int,
) -> tuple[GuildLogSettings, bool]:
    """Remove ``channel_id`` from the guild's ignored channels list."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    current = list(settings.ignored_channel_ids or [])
    if channel_id not in current:
        return settings, False
    settings.ignored_channel_ids = [cid for cid in current if cid != channel_id]
    return settings, True


async def set_media_log_channel(
    session: AsyncSession,
    guild_id: int,
    channel_id: int | None,
) -> tuple[GuildLogSettings, int | None]:
    """Set or clear the per-guild media log channel (D5)."""
    settings = await get_or_create_log_settings(session, guild_id, lock=True)
    previous = settings.media_log_channel_id
    settings.media_log_channel_id = channel_id
    return settings, previous


async def record_bot_audit_event(
    session: AsyncSession,
    guild_id: int,
    *,
    event_type: str,
    actor_user_id: int | None = None,
    subject_user_id: int | None = None,
    succeeded: bool = True,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    """Write a bot-action ``AuditEvent`` without requiring economy accounts."""
    await ensure_guild_settings(session, guild_id)
    actor_acct = (
        await find_account(session, guild_id, actor_user_id) if actor_user_id is not None else None
    )
    subject_acct = (
        await find_account(session, guild_id, subject_user_id)
        if subject_user_id is not None
        else None
    )
    row = AuditEvent(
        guild_id=guild_id,
        actor_account_id=actor_acct.id if actor_acct else None,
        subject_account_id=subject_acct.id if subject_acct else None,
        actor_user_id=actor_user_id,
        subject_user_id=subject_user_id,
        event_type=event_type,
        succeeded=succeeded,
        details=dict(details or {}),
        posted_at=None,
    )
    session.add(row)
    return row


async def read_content_mode_for_insert(
    session: AsyncSession,
    guild_id: int,
) -> MessageContentMode | None:
    """Read the guild's authoritative D2 content mode inside the insert transaction.

    Takes a ``FOR SHARE`` lock on the settings row, so it waits for any in-flight
    ``/logging content_mode`` write (which holds ``FOR UPDATE``) and always sees the
    committed mode. This, not the in-memory cache, decides whether message text is
    stored, so a stale cache or another bot process can never persist text after an
    owner switches to ``channel`` mode.
    """
    mode = (
        await session.execute(
            select(GuildLogSettings.message_content_mode)
            .where(GuildLogSettings.guild_id == guild_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    return MessageContentMode(mode) if mode else None


async def insert_server_log_event(
    session: AsyncSession,
    guild_id: int,
    *,
    category: LogCategory | str,
    event_type: str,
    actor_user_id: int | None = None,
    subject_user_id: int | None = None,
    channel_id: int | None = None,
    details: dict[str, Any] | None = None,
    content: dict[str, Any] | None = None,
    ensure_parent: bool = True,
) -> ServerLogEvent:
    """Persist one server-event row (15-day retention)."""
    if ensure_parent:
        await ensure_guild_settings(session, guild_id)
    cat_val = category.value if isinstance(category, LogCategory) else category
    row = ServerLogEvent(
        guild_id=guild_id,
        category=cat_val,
        event_type=event_type,
        actor_user_id=actor_user_id,
        subject_user_id=subject_user_id,
        channel_id=channel_id,
        details=dict(details or {}),
        content=dict(content) if content is not None else None,
    )
    session.add(row)
    return row


async def claim_unposted_audit_events(
    session: AsyncSession,
    *,
    limit: int = OUTBOX_BATCH_SIZE,
    lease_seconds: int = 120,
) -> list[tuple[AuditEvent, int | None, int | None]]:
    """Lease and return the oldest unposted ``AuditEvent`` rows with resolved user IDs.

    Atomically sets ``outbox_claimed_until = now() + lease`` in a single
    ``UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED) RETURNING``
    statement so committing the claim holds a lease across Discord HTTP sends
    without keeping a database transaction open.
    """
    claim_ids = (
        select(AuditEvent.id)
        .where(
            AuditEvent.posted_at.is_(None),
            or_(
                AuditEvent.outbox_claimed_until.is_(None),
                AuditEvent.outbox_claimed_until < func.now(),
            ),
        )
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    stmt = (
        update(AuditEvent)
        .where(AuditEvent.id.in_(claim_ids))
        .values(
            outbox_claimed_until=func.now() + cast(timedelta(seconds=lease_seconds), Interval),
        )
        .returning(AuditEvent)
    )
    events = list((await session.execute(stmt)).scalars().all())
    if not events:
        return []
    events.sort(key=lambda ev: (ev.created_at, ev.id))

    acct_ids: set[uuid.UUID] = set()
    for ev in events:
        if ev.actor_user_id is None and ev.actor_account_id is not None:
            acct_ids.add(ev.actor_account_id)
        if ev.subject_user_id is None and ev.subject_account_id is not None:
            acct_ids.add(ev.subject_account_id)

    acct_users: dict[uuid.UUID, int] = {}
    if acct_ids:
        rows = (
            await session.execute(
                select(EconomyAccount.id, EconomyAccount.user_id).where(
                    EconomyAccount.id.in_(list(acct_ids))
                )
            )
        ).all()
        acct_users = {acct_id: uid for acct_id, uid in rows}

    result: list[tuple[AuditEvent, int | None, int | None]] = []
    for ev in events:
        actor_uid = ev.actor_user_id
        if actor_uid is None and ev.actor_account_id is not None:
            actor_uid = acct_users.get(ev.actor_account_id)
        subject_uid = ev.subject_user_id
        if subject_uid is None and ev.subject_account_id is not None:
            subject_uid = acct_users.get(ev.subject_account_id)
        result.append((ev, actor_uid, subject_uid))
    return result


async def renew_audit_event_lease(
    session: AsyncSession,
    event_id: uuid.UUID,
    claimed_until: datetime | None,
    *,
    lease_seconds: int = 120,
) -> datetime | None:
    """Re-verify and extend this worker's lease on one event just before sending it.

    Succeeds only while the row is unposted and still carries the exact lease value this
    worker set. Returns the new lease, or ``None`` if the lease expired and another worker
    reclaimed (or already posted) the event, in which case the caller must not send it.
    """
    if claimed_until is None:
        return None
    result = await session.execute(
        update(AuditEvent)
        .where(
            AuditEvent.id == event_id,
            AuditEvent.posted_at.is_(None),
            AuditEvent.outbox_claimed_until == claimed_until,
        )
        .values(
            outbox_claimed_until=func.now() + cast(timedelta(seconds=lease_seconds), Interval),
        )
        .returning(AuditEvent.outbox_claimed_until)
    )
    return result.scalar_one_or_none()


async def mark_audit_events_posted(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
    *,
    posted_at: datetime | None = None,
) -> int:
    """Mark a batch of ``AuditEvent`` rows as posted."""
    ids = list(event_ids)
    if not ids:
        return 0
    when = posted_at or datetime.now(UTC)
    result = await session.execute(
        update(AuditEvent)
        .where(AuditEvent.id.in_(ids))
        .values(posted_at=when, outbox_claimed_until=None)
    )
    return int(result.rowcount or 0)


async def purge_expired_logs(
    session: AsyncSession,
    *,
    now_utc: datetime | None = None,
    batch_size: int = PURGE_BATCH_SIZE,
) -> tuple[int, int]:
    """Delete up to ``batch_size`` expired rows from each log table (D3).

    Returns ``(deleted_server_log_events, deleted_audit_events)``.
    """
    server_cutoff, audit_cutoff = retention_cutoffs(now_utc or datetime.now(UTC))

    server_ids = (
        select(ServerLogEvent.id).where(ServerLogEvent.created_at < server_cutoff).limit(batch_size)
    )
    server_res = await session.execute(
        delete(ServerLogEvent).where(ServerLogEvent.id.in_(server_ids))
    )

    audit_ids = select(AuditEvent.id).where(AuditEvent.created_at < audit_cutoff).limit(batch_size)
    audit_res = await session.execute(delete(AuditEvent).where(AuditEvent.id.in_(audit_ids)))

    return int(server_res.rowcount or 0), int(audit_res.rowcount or 0)


async def search_unified_audit(
    session: AsyncSession,
    guild_id: int,
    *,
    category: str | None = None,
    subject_user_id: int | None = None,
    actor_user_id: int | None = None,
    event_type: str | None = None,
    days: int = 7,
    limit: int = 10,
    offset: int = 0,
    now_utc: datetime | None = None,
) -> tuple[list[UnifiedAuditEntry], int]:
    """Search across ``audit_events`` and ``server_log_events``, newest first."""
    moment = now_utc or datetime.now(UTC)
    cutoff = moment - timedelta(days=days)

    include_bot_actions = category is None or category == LogCategory.BOT_ACTIONS.value
    include_server_events = category is None or category != LogCategory.BOT_ACTIONS.value

    legs = []

    if include_bot_actions:
        actor_acct = aliased(EconomyAccount)
        subject_acct = aliased(EconomyAccount)
        raw_meta_actor = AuditEvent.details["actor_user_id"].astext
        meta_actor = case(
            (
                and_(
                    raw_meta_actor.op("~")(r"^[0-9]{1,19}$"),
                    or_(
                        func.length(raw_meta_actor) < 19,
                        raw_meta_actor <= "9223372036854775807",
                    ),
                ),
                cast(raw_meta_actor, BigInteger),
            ),
            else_=cast(null(), BigInteger),
        )
        resolved_actor = func.coalesce(AuditEvent.actor_user_id, actor_acct.user_id, meta_actor)
        resolved_subject = func.coalesce(AuditEvent.subject_user_id, subject_acct.user_id)

        audit_filters = [
            AuditEvent.guild_id == guild_id,
            AuditEvent.created_at >= cutoff,
        ]
        if event_type:
            audit_filters.append(AuditEvent.event_type == event_type)
        if actor_user_id is not None:
            audit_filters.append(resolved_actor == actor_user_id)
        if subject_user_id is not None:
            audit_filters.append(resolved_subject == subject_user_id)

        audit_leg = (
            select(
                literal("bot_action").label("source"),
                literal(LogCategory.BOT_ACTIONS.value).label("category"),
                AuditEvent.event_type.label("event_type"),
                AuditEvent.created_at.label("created_at"),
                AuditEvent.id.label("row_id"),
                resolved_actor.label("actor_user_id"),
                resolved_subject.label("subject_user_id"),
                cast(null(), BigInteger).label("channel_id"),
                AuditEvent.succeeded.label("succeeded"),
                AuditEvent.details.label("details"),
                cast(null(), JSONB).label("content"),
            )
            .outerjoin(actor_acct, AuditEvent.actor_account_id == actor_acct.id)
            .outerjoin(subject_acct, AuditEvent.subject_account_id == subject_acct.id)
            .where(*audit_filters)
        )
        legs.append(audit_leg)

    if include_server_events:
        server_filters = [
            ServerLogEvent.guild_id == guild_id,
            ServerLogEvent.created_at >= cutoff,
        ]
        if category is not None:
            server_filters.append(ServerLogEvent.category == category)
        if event_type:
            server_filters.append(ServerLogEvent.event_type == event_type)
        if actor_user_id is not None:
            server_filters.append(ServerLogEvent.actor_user_id == actor_user_id)
        if subject_user_id is not None:
            server_filters.append(ServerLogEvent.subject_user_id == subject_user_id)

        server_leg = select(
            literal("server_event").label("source"),
            ServerLogEvent.category.label("category"),
            ServerLogEvent.event_type.label("event_type"),
            ServerLogEvent.created_at.label("created_at"),
            ServerLogEvent.id.label("row_id"),
            ServerLogEvent.actor_user_id.label("actor_user_id"),
            ServerLogEvent.subject_user_id.label("subject_user_id"),
            ServerLogEvent.channel_id.label("channel_id"),
            literal(True).label("succeeded"),
            ServerLogEvent.details.label("details"),
            ServerLogEvent.content.label("content"),
        ).where(*server_filters)
        legs.append(server_leg)

    if not legs:
        return [], 0

    combined = union_all(*legs).subquery() if len(legs) > 1 else legs[0].subquery()

    total = (await session.execute(select(func.count()).select_from(combined))).scalar_one()
    if total == 0:
        return [], 0

    stmt = (
        select(combined)
        .order_by(combined.c.created_at.desc(), combined.c.row_id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(stmt)).all()
    entries = [
        UnifiedAuditEntry(
            source=row.source,
            category=row.category,
            event_type=row.event_type,
            created_at=row.created_at,
            actor_user_id=row.actor_user_id,
            subject_user_id=row.subject_user_id,
            channel_id=row.channel_id,
            succeeded=bool(row.succeeded),
            details=dict(row.details or {}),
            content=dict(row.content) if row.content is not None else None,
        )
        for row in rows
    ]
    return entries, int(total)
