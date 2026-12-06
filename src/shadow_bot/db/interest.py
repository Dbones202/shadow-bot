"""Database operations for bank interest policies and idempotent payout runs.

Idempotency rests on ``interest_runs``'s unique constraint on
``(guild_id, period_start_utc)``: ``execute_interest_run`` claims the period
with ``INSERT ... ON CONFLICT DO NOTHING RETURNING id`` before touching any
balances, so a restart or overlapping poll can never pay the same period twice.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db.economy import _audit, _ledger
from shadow_bot.db.models import EconomyAccount, GuildSettings, InterestPolicy, InterestRun
from shadow_bot.domain.interest import calculate_interest


async def get_policy(session: AsyncSession, guild_id: int) -> InterestPolicy | None:
    return await session.get(InterestPolicy, guild_id)


async def upsert_policy(
    session: AsyncSession,
    guild_id: int,
    *,
    rate: Decimal,
    weekday: int,
    local_time: time,
    enabled: bool = True,
    now: datetime | None = None,
) -> InterestPolicy:
    """Create or update a guild's weekly interest policy.

    Explicitly stamps ``updated_at`` so enabling or changing a schedule never
    triggers a retroactive payout for a previous week's window.
    """
    timestamp = now or datetime.now(UTC)
    policy = await session.get(InterestPolicy, guild_id)
    if policy is None:
        policy = InterestPolicy(
            guild_id=guild_id,
            enabled=enabled,
            rate=rate,
            weekday=weekday,
            local_time=local_time,
            created_at=timestamp,
            updated_at=timestamp,
        )
        session.add(policy)
    else:
        policy.enabled = enabled
        policy.rate = rate
        policy.weekday = weekday
        policy.local_time = local_time
        policy.updated_at = timestamp
    return policy


async def set_enabled(
    session: AsyncSession,
    guild_id: int,
    enabled: bool,
    *,
    now: datetime | None = None,
) -> InterestPolicy | None:
    """Enable or disable an existing interest policy without altering its schedule."""
    policy = await session.get(InterestPolicy, guild_id)
    if policy is None:
        return None
    policy.enabled = enabled
    policy.updated_at = now or datetime.now(UTC)
    return policy


async def recent_runs(session: AsyncSession, guild_id: int, *, limit: int = 5) -> list[InterestRun]:
    stmt = (
        select(InterestRun)
        .where(InterestRun.guild_id == guild_id)
        .order_by(InterestRun.period_start_utc.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def preview_interest(
    session: AsyncSession, guild_id: int, *, rate: Decimal
) -> tuple[int, int]:
    """Read-only estimate of ``(accounts_paid, total_paid)`` at current bank balances."""
    if rate <= 0:
        return 0, 0
    banks = (
        (
            await session.execute(
                select(EconomyAccount.bank).where(
                    EconomyAccount.guild_id == guild_id,
                    EconomyAccount.bank > 0,
                )
            )
        )
        .scalars()
        .all()
    )
    accounts_paid = 0
    total_paid = 0
    for bank in banks:
        payout = calculate_interest(bank, rate)
        if payout > 0:
            accounts_paid += 1
            total_paid += payout
    return accounts_paid, total_paid


async def list_enabled_policies(
    session: AsyncSession,
) -> list[tuple[InterestPolicy, GuildSettings]]:
    """Every enabled interest policy belonging to a guild whose economy is enabled."""
    stmt = (
        select(InterestPolicy, GuildSettings)
        .join(GuildSettings, GuildSettings.guild_id == InterestPolicy.guild_id)
        .where(
            InterestPolicy.enabled.is_(True),
            GuildSettings.economy_enabled.is_(True),
        )
    )
    return [(policy, settings) for policy, settings in (await session.execute(stmt)).all()]


async def execute_interest_run(
    session: AsyncSession,
    guild_id: int,
    *,
    period_start_utc: datetime,
    rate: Decimal,
    now: datetime | None = None,
) -> InterestRun | None:
    """Atomically pay one weekly interest period if it has not already run.

    Returns the persisted ``InterestRun`` when this call claimed and paid the
    period, or ``None`` if ``(guild_id, period_start_utc)`` was already
    recorded. Positive bank accounts are locked in ascending ``user_id`` order
    to stay deadlock-free alongside member banking commands.
    """
    run_id = uuid.uuid4()
    completed_at = now or datetime.now(UTC)

    claimed = (
        await session.execute(
            pg_insert(InterestRun)
            .values(
                id=run_id,
                guild_id=guild_id,
                period_start_utc=period_start_utc,
                completed_at=completed_at,
                accounts_paid=0,
                total_paid=0,
            )
            .on_conflict_do_nothing(index_elements=["guild_id", "period_start_utc"])
            .returning(InterestRun.id)
        )
    ).scalar_one_or_none()
    if claimed is None:
        return None

    accounts = (
        (
            await session.execute(
                select(EconomyAccount)
                .where(
                    EconomyAccount.guild_id == guild_id,
                    EconomyAccount.bank > 0,
                )
                .order_by(EconomyAccount.user_id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    accounts_paid = 0
    total_paid = 0
    period_iso = period_start_utc.isoformat()
    rate_str = str(rate)

    for account in accounts:
        payout = calculate_interest(account.bank, rate)
        if payout <= 0:
            continue
        account.bank += payout
        accounts_paid += 1
        total_paid += payout
        session.add(
            _ledger(
                guild_id=guild_id,
                correlation_id=run_id,
                subject=account,
                category="interest",
                bank_delta=payout,
                amount=payout,
                details={"rate": rate_str, "period_start_utc": period_iso},
            )
        )

    run = await session.get(InterestRun, run_id)
    assert run is not None
    run.accounts_paid = accounts_paid
    run.total_paid = total_paid
    run.completed_at = datetime.now(UTC)

    session.add(
        _audit(
            guild_id=guild_id,
            event_type="interest_paid",
            succeeded=True,
            subject=None,
            actor=None,
            details={
                "run_id": str(run_id),
                "period_start_utc": period_iso,
                "rate": rate_str,
                "accounts_paid": accounts_paid,
                "total_paid": total_paid,
            },
        )
    )
    return run
