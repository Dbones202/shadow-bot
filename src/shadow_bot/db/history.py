"""Read-only database queries for member transaction history and guild audit logs."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shadow_bot.db.economy import find_account
from shadow_bot.db.models import AuditEvent, EconomyAccount, LedgerEntry
from shadow_bot.domain.history import AuditRow, LedgerRow


async def list_member_history(
    session: AsyncSession,
    guild_id: int,
    user_id: int,
    *,
    categories: Sequence[str] | None = None,
    limit: int = 10,
    offset: int = 0,
) -> tuple[list[LedgerRow], int]:
    """Fetch one page of a member's ledger entries, newest first.

    Uses ``find_account`` rather than creating an account so inspecting a
    member who has never interacted with the economy leaves the database
    untouched.
    """
    account = await find_account(session, guild_id, user_id)
    if account is None:
        return [], 0

    filters = [
        LedgerEntry.guild_id == guild_id,
        LedgerEntry.subject_account_id == account.id,
    ]
    if categories:
        filters.append(LedgerEntry.category.in_(list(categories)))

    total = (
        await session.execute(select(func.count()).select_from(LedgerEntry).where(*filters))
    ).scalar_one()
    if total == 0:
        return [], 0

    counterparty = aliased(EconomyAccount)
    actor = aliased(EconomyAccount)
    stmt = (
        select(
            LedgerEntry,
            counterparty.user_id.label("counterparty_user_id"),
            actor.user_id.label("actor_user_id"),
        )
        .outerjoin(counterparty, LedgerEntry.counterparty_account_id == counterparty.id)
        .outerjoin(actor, LedgerEntry.actor_account_id == actor.id)
        .where(*filters)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.execute(stmt)
    rows = [
        LedgerRow(
            category=entry.category,
            cash_delta=entry.cash_delta,
            bank_delta=entry.bank_delta,
            attempted_amount=entry.attempted_amount,
            applied_amount=entry.applied_amount,
            details=dict(entry.details or {}),
            created_at=entry.created_at,
            counterparty_user_id=counterparty_uid,
            actor_user_id=actor_uid,
        )
        for entry, counterparty_uid, actor_uid in result.all()
    ]
    return rows, total


async def list_audit_events(
    session: AsyncSession,
    guild_id: int,
    *,
    subject_user_id: int | None = None,
    event_type: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> tuple[list[AuditRow], int]:
    """Fetch one page of guild audit events, newest first."""
    filters = [AuditEvent.guild_id == guild_id]

    if subject_user_id is not None:
        account = await find_account(session, guild_id, subject_user_id)
        if account is None:
            return [], 0
        filters.append(AuditEvent.subject_account_id == account.id)

    if event_type:
        filters.append(AuditEvent.event_type == event_type)

    total = (
        await session.execute(select(func.count()).select_from(AuditEvent).where(*filters))
    ).scalar_one()
    if total == 0:
        return [], 0

    actor = aliased(EconomyAccount)
    subject = aliased(EconomyAccount)
    stmt = (
        select(
            AuditEvent,
            actor.user_id.label("actor_user_id"),
            subject.user_id.label("subject_user_id"),
        )
        .outerjoin(actor, AuditEvent.actor_account_id == actor.id)
        .outerjoin(subject, AuditEvent.subject_account_id == subject.id)
        .where(*filters)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.execute(stmt)
    rows = [
        AuditRow(
            event_type=event.event_type,
            succeeded=event.succeeded,
            details=dict(event.details or {}),
            created_at=event.created_at,
            actor_user_id=actor_uid,
            subject_user_id=subject_uid,
        )
        for event, actor_uid, subject_uid in result.all()
    ]
    return rows, total
