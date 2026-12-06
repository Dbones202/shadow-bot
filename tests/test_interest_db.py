"""Integration tests for automated bank interest against PostgreSQL.

Verifies idempotent period claiming, concurrent race safety, positive-bank-only
payouts, ledger correlation IDs, and audit logging. Skipped unless
TEST_DATABASE_URL is set.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, time
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import interest as interest_db
from shadow_bot.db.models import AuditEvent, EconomyAccount, GuildSettings, InterestRun, LedgerEntry

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 999_000_000_000_000_001
OWNER = 100_000_000_000_000_001
ALICE = 200_000_000_000_000_002
BOB = 300_000_000_000_000_003
CAROL = 400_000_000_000_000_004


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(text("TRUNCATE guild_settings CASCADE"))
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True, timezone="America/Denver"))

    yield maker
    await engine.dispose()


async def test_policy_upsert_toggle_and_list_enabled(sessions) -> None:
    async with sessions.begin() as session:
        await interest_db.upsert_policy(
            session,
            GUILD,
            rate=Decimal("0.025"),
            weekday=6,
            local_time=time(9, 0),
            enabled=True,
        )

    async with sessions() as session:
        policy = await interest_db.get_policy(session, GUILD)
        assert policy is not None
        assert policy.enabled is True
        assert policy.rate == Decimal("0.0250000000")
        assert len(await interest_db.list_enabled_policies(session)) == 1

    async with sessions.begin() as session:
        await interest_db.set_enabled(session, GUILD, False)

    async with sessions() as session:
        assert await interest_db.list_enabled_policies(session) == []


async def test_execute_interest_run_pays_only_positive_banks_and_is_idempotent(sessions) -> None:
    async with sessions.begin() as session:
        # Alice: positive bank 1000 -> +50 at 5%
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=1000, destination="bank"
        )
        # Bob: zero bank (only cash) -> 0
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=BOB, amount=500, destination="cash"
        )
        # Carol: negative bank -> 0
        await economy.remove_currency(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=CAROL,
            amount=500,
            source="bank",
            floor=-10_000,
        )

    async with sessions() as session:
        est_accounts, est_total = await interest_db.preview_interest(
            session, GUILD, rate=Decimal("0.05")
        )
        assert (est_accounts, est_total) == (1, 50)

    period = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)
    async with sessions.begin() as session:
        run = await interest_db.execute_interest_run(
            session, GUILD, period_start_utc=period, rate=Decimal("0.05")
        )
    assert run is not None
    assert run.accounts_paid == 1
    assert run.total_paid == 50

    # Re-running the exact same period after a restart must be a no-op.
    async with sessions.begin() as session:
        second = await interest_db.execute_interest_run(
            session, GUILD, period_start_utc=period, rate=Decimal("0.05")
        )
    assert second is None

    async with sessions() as session:
        alice = await economy.find_account(session, GUILD, ALICE)
        bob = await economy.find_account(session, GUILD, BOB)
        carol = await economy.find_account(session, GUILD, CAROL)
        assert alice is not None and alice.bank == 1050
        assert bob is not None and bob.bank == 0
        assert carol is not None and carol.bank == -500

        ledger_rows = (
            (await session.execute(select(LedgerEntry).where(LedgerEntry.category == "interest")))
            .scalars()
            .all()
        )
        assert len(ledger_rows) == 1
        assert ledger_rows[0].correlation_id == run.id
        assert ledger_rows[0].bank_delta == 50

        audits = (
            (
                await session.execute(
                    select(AuditEvent).where(AuditEvent.event_type == "interest_paid")
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        assert audits[0].details["total_paid"] == 50


async def test_concurrent_interest_runs_for_same_period_pay_only_once(sessions) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=2000, destination="bank"
        )

    period = datetime(2026, 12, 13, 7, 0, tzinfo=UTC)

    async def worker() -> InterestRun | None:
        async with sessions.begin() as session:
            return await interest_db.execute_interest_run(
                session, GUILD, period_start_utc=period, rate=Decimal("0.10")
            )

    results = await asyncio.gather(worker(), worker())
    winners = [r for r in results if r is not None]
    assert len(winners) == 1

    async with sessions() as session:
        account = (
            await session.execute(
                select(EconomyAccount).where(
                    EconomyAccount.guild_id == GUILD, EconomyAccount.user_id == ALICE
                )
            )
        ).scalar_one()
        assert account.bank == 2200
