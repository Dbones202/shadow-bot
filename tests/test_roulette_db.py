"""PostgreSQL integration tests for `/roulette` row locking and ledger writes."""

from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import history as history_db
from shadow_bot.db import roulette as roulette_db
from shadow_bot.db.models import GuildSettings, LedgerEntry
from shadow_bot.domain.amounts import AmountError
from shadow_bot.domain.history import categories_for_filter
from shadow_bot.domain.roulette import RouletteError, parse_bet

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 777_000_000_000_000_001
ALICE = 111_000_000_000_000_071


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(
            text("TRUNCATE ledger_entries, economy_accounts, guild_settings CASCADE")
        )
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True))

    yield maker
    await engine.dispose()


async def _set_cash(maker, user_id: int, cash: int) -> None:
    async with maker.begin() as session:
        acc = await economy.get_or_create_account(session, GUILD, user_id, lock=True)
        acc.cash = cash


async def test_spin_roulette_updates_cash_and_writes_ledger(sessions) -> None:
    await _set_cash(sessions, ALICE, 1_000)

    async with sessions.begin() as session:
        acc, res = await roulette_db.spin_roulette(
            session, GUILD, ALICE, raw_amount="half", bet=parse_bet("1st12"), roll=5
        )
        assert res.won is True
        assert res.wager == 500
        assert res.net_delta == 1_000
        assert acc.cash == 2_000

    async with sessions.begin() as session:
        acc2, res2 = await roulette_db.spin_roulette(
            session, GUILD, ALICE, raw_amount="all", bet=parse_bet("red"), roll=0
        )
        assert res2.won is False
        assert res2.net_delta == -2_000
        assert acc2.cash == 0

    async with sessions() as session:
        entries = (
            (await session.execute(select(LedgerEntry).order_by(LedgerEntry.created_at)))
            .scalars()
            .all()
        )
        assert [e.category for e in entries] == ["roulette_win", "roulette_loss"]
        assert entries[0].cash_delta == 1_000
        assert entries[1].cash_delta == -2_000

        game_rows, game_total = await history_db.list_member_history(
            session,
            GUILD,
            ALICE,
            categories=categories_for_filter("games"),
        )
        assert game_total == 2
        assert {r.category for r in game_rows} == {"roulette_win", "roulette_loss"}


async def test_rejected_wager_leaves_balance_and_ledger_untouched(sessions) -> None:
    await _set_cash(sessions, ALICE, 200)
    with pytest.raises((AmountError, RouletteError)):
        async with sessions.begin() as session:
            await roulette_db.spin_roulette(
                session, GUILD, ALICE, raw_amount="500", bet=parse_bet("red"), roll=1
            )

    async with sessions() as session:
        acc = await economy.find_account(session, GUILD, ALICE)
        assert acc is not None and acc.cash == 200
        entries = (await session.execute(select(LedgerEntry))).scalars().all()
        assert entries == []


async def test_concurrent_all_in_losses_never_overdraft(sessions) -> None:
    """Six concurrent `all` losing spins on 500 cash must allow only one spin to succeed."""
    await _set_cash(sessions, ALICE, 500)

    async def spin_loss() -> bool:
        try:
            async with sessions.begin() as session:
                await roulette_db.spin_roulette(
                    session, GUILD, ALICE, raw_amount="all", bet=parse_bet("red"), roll=0
                )
                return True
        except (AmountError, RouletteError):
            return False

    outcomes = await asyncio.gather(*(spin_loss() for _ in range(6)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 5

    async with sessions() as session:
        acc = await economy.find_account(session, GUILD, ALICE)
        assert acc is not None
        assert acc.cash == 0
        entries = (await session.execute(select(LedgerEntry))).scalars().all()
        assert len(entries) == 1
        assert entries[0].category == "roulette_loss"
