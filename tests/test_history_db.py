"""Integration tests for transaction history and audit log queries against PostgreSQL.

Skipped unless TEST_DATABASE_URL is set — see test_economy_db.py's docstring.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import history as history_db
from shadow_bot.db.member_cleanup import delete_member_economy
from shadow_bot.db.models import GuildSettings

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 777_000_000_000_000_001
OWNER = 100_000_000_000_000_001
ALICE = 200_000_000_000_000_002
BOB = 300_000_000_000_000_003


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(text("TRUNCATE guild_settings CASCADE"))
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True))

    yield maker
    await engine.dispose()


async def test_member_with_no_account_has_empty_history_without_creating_row(sessions) -> None:
    async with sessions() as session:
        rows, total = await history_db.list_member_history(session, GUILD, ALICE)
        assert rows == []
        assert total == 0
        assert await economy.find_account(session, GUILD, ALICE) is None


async def test_member_history_orders_newest_first_filters_and_resolves_counterparty(
    sessions,
) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=1000, destination="cash"
        )
    async with sessions.begin() as session:
        await economy.deposit(session, GUILD, ALICE, 400)
    async with sessions.begin() as session:
        await economy.pay(session, GUILD, ALICE, BOB, 250)

    async with sessions() as session:
        rows, total = await history_db.list_member_history(session, GUILD, ALICE, limit=2, offset=0)
        assert total == 3
        assert [r.category for r in rows] == ["pay_sent", "deposit"]
        assert rows[0].counterparty_user_id == BOB

        page2, total2 = await history_db.list_member_history(
            session, GUILD, ALICE, limit=2, offset=2
        )
        assert total2 == 3
        assert [r.category for r in page2] == ["admin_grant"]

        banking_only, banking_total = await history_db.list_member_history(
            session, GUILD, ALICE, categories=("deposit", "withdraw", "pay_sent", "pay_received")
        )
        assert banking_total == 2
        assert [r.category for r in banking_only] == ["pay_sent", "deposit"]


async def test_departed_counterparty_resolves_to_none(sessions) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=500, destination="cash"
        )
        await economy.pay(session, GUILD, ALICE, BOB, 100)

    async with sessions.begin() as session:
        await delete_member_economy(session, GUILD, BOB)

    async with sessions() as session:
        rows, total = await history_db.list_member_history(
            session, GUILD, ALICE, categories=("pay_sent",)
        )
        assert total == 1
        assert rows[0].counterparty_user_id is None


async def test_audit_events_filter_by_subject_and_event_type(sessions) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=500, destination="cash"
        )
    async with sessions.begin() as session:
        await economy.remove_currency(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=ALICE,
            amount=100,
            source="cash",
            floor=-1000,
        )
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=BOB, amount=200, destination="bank"
        )

    async with sessions() as session:
        all_rows, total = await history_db.list_audit_events(session, GUILD)
        assert total == 3
        assert [r.event_type for r in all_rows] == [
            "currency_created",
            "currency_removed",
            "currency_created",
        ]
        assert all_rows[0].subject_user_id == BOB

        alice_rows, alice_total = await history_db.list_audit_events(
            session, GUILD, subject_user_id=ALICE
        )
        assert alice_total == 2
        assert all(r.subject_user_id == ALICE for r in alice_rows)

        removed_rows, removed_total = await history_db.list_audit_events(
            session, GUILD, event_type="currency_removed"
        )
        assert removed_total == 1
        assert removed_rows[0].details["removed"] == 100
