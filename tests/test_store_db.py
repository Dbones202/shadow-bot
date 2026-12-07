"""Integration tests for the store and inventory against a real PostgreSQL
database. Skipped unless TEST_DATABASE_URL is set — see test_economy_db.py's
module docstring for how to run these locally.
"""

from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import store as store_db
from shadow_bot.db.models import GuildSettings, LedgerEntry
from shadow_bot.domain.store import EffectType, StoreError

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 999_000_000_000_000_002
OWNER = 999_000_000_000_000_009
ALICE = 111_000_000_000_000_011
BOB = 222_000_000_000_000_022


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(
            text(
                "TRUNCATE ledger_entries, inventory_items, store_items, economy_accounts, "
                "guild_settings CASCADE"
            )
        )
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True))

    yield maker
    await engine.dispose()


async def _grant_cash(maker, user_id: int, cash: int) -> None:
    async with maker.begin() as session:
        account = await economy.get_or_create_account(session, GUILD, user_id, lock=True)
        account.cash = cash


async def _add_item(maker, *, name: str, price: int, stock: int | None = None):
    async with maker.begin() as session:
        item = await store_db.create_item(
            session,
            GUILD,
            name=name,
            description="",
            price=price,
            stock=stock,
            created_by=OWNER,
        )
        await session.flush()
        return item.id


async def test_purchase_deducts_cash_and_adds_inventory(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    item_id = await _add_item(sessions, name="Hat", price=100)

    async with sessions.begin() as session:
        account, item, inventory = await store_db.purchase(session, GUILD, ALICE, item_id, 2)
        assert account.cash == 800
        assert inventory.quantity == 2
        assert item.name == "Hat"


async def test_purchase_twice_accumulates_quantity_in_one_row(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    item_id = await _add_item(sessions, name="Hat", price=100)

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 1)
    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 2)

    async with sessions() as session:
        account = await economy.get_or_create_account(session, GUILD, ALICE)
        rows = await store_db.get_inventory(session, account.id)
    assert len(rows) == 1
    assert rows[0].quantity == 3


async def test_purchase_rejects_insufficient_cash(sessions) -> None:
    await _grant_cash(sessions, ALICE, 50)
    item_id = await _add_item(sessions, name="Hat", price=100)

    with pytest.raises(StoreError):
        async with sessions.begin() as session:
            await store_db.purchase(session, GUILD, ALICE, item_id, 1)

    async with sessions() as session:
        account = await economy.get_or_create_account(session, GUILD, ALICE)
        assert account.cash == 50


async def test_purchase_decrements_finite_stock(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    item_id = await _add_item(sessions, name="Limited", price=10, stock=2)

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 2)

    async with sessions() as session:
        item = await store_db.get_item(session, GUILD, "Limited")
        assert item.stock == 0

    await _grant_cash(sessions, BOB, 1_000)
    with pytest.raises(StoreError):
        async with sessions.begin() as session:
            await store_db.purchase(session, GUILD, BOB, item_id, 1)


async def test_purchase_writes_a_ledger_entry(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    item_id = await _add_item(sessions, name="Hat", price=100)

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 1)

    async with sessions() as session:
        stmt = select(LedgerEntry).where(LedgerEntry.category == "store_purchase")
        entries = (await session.execute(stmt)).scalars().all()
    assert len(entries) == 1
    assert entries[0].cash_delta == -100


async def test_disabled_item_cannot_be_bought(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    item_id = await _add_item(sessions, name="Hat", price=100)

    async with sessions.begin() as session:
        item = await store_db.get_item(session, GUILD, "Hat")
        await store_db.set_item_fields(item, enabled=False)

    with pytest.raises(StoreError):
        async with sessions.begin() as session:
            await store_db.purchase(session, GUILD, ALICE, item_id, 1)


async def test_get_item_is_case_insensitive(sessions) -> None:
    await _add_item(sessions, name="Golden Hat", price=100)
    async with sessions() as session:
        assert await store_db.get_item(session, GUILD, "golden hat") is not None


async def test_set_item_fields_unlimited_stock_clears_finite_stock(sessions) -> None:
    await _add_item(sessions, name="Limited", price=10, stock=5)

    async with sessions.begin() as session:
        item = await store_db.get_item(session, GUILD, "Limited")
        await store_db.set_item_fields(item, stock_unlimited=True)

    async with sessions() as session:
        item = await store_db.get_item(session, GUILD, "Limited")
        assert item.stock is None


async def test_create_and_edit_item_effects_and_usable_inventory(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)

    async with sessions.begin() as session:
        item = await store_db.create_item(
            session,
            GUILD,
            name="VIP Pass",
            description="Grants VIP",
            price=250,
            stock=5,
            created_by=OWNER,
            effect_type=EffectType.GRANT_ROLE,
            effect_data={"role_id": "123456", "auto_use": True},
        )
        await session.flush()
        item_id = item.id

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 2)

    async with sessions() as session:
        usable = await store_db.list_usable_inventory(session, GUILD, ALICE)
        assert len(usable) == 1
        assert usable[0][0].name == "VIP Pass"
        assert usable[0][1] == 2

    # Consume 1 -> remaining 1; consume 2nd -> row deleted + ledger entries written.
    async with sessions.begin() as session:
        _, _, rem1, corr1 = await store_db.consume_item(session, GUILD, ALICE, item_id)
        assert rem1 == 1
    async with sessions.begin() as session:
        _, _, rem2, corr2 = await store_db.consume_item(
            session,
            GUILD,
            ALICE,
            item_id,
            expected_effect_type="grant_role",
            expected_effect_data={"role_id": "123456", "auto_use": True},
        )
        assert rem2 == 0
        assert corr1 != corr2

    async with sessions() as session:
        assert await store_db.list_usable_inventory(session, GUILD, ALICE) == []
        uses = (
            (await session.execute(select(LedgerEntry).where(LedgerEntry.category == "store_use")))
            .scalars()
            .all()
        )
        assert len(uses) == 2

    # Refund restores inventory cleanly and writes a correlated store_use_refund ledger entry.
    async with sessions.begin() as session:
        await store_db.refund_consumed_item(
            session, GUILD, ALICE, item_id, quantity=1, item_name="VIP Pass", correlation_id=corr2
        )
    async with sessions() as session:
        usable_after = await store_db.list_usable_inventory(session, GUILD, ALICE)
        assert len(usable_after) == 1 and usable_after[0][1] == 1
        refunds = (
            (
                await session.execute(
                    select(LedgerEntry).where(LedgerEntry.category == "store_use_refund")
                )
            )
            .scalars()
            .all()
        )
        assert len(refunds) == 1
        assert refunds[0].correlation_id == corr2

    # Edit effect transitions: grant_role -> announce -> none.
    async with sessions.begin() as session:
        stored = await store_db.get_item(session, GUILD, "vip pass", lock=True)
        assert stored is not None
        await store_db.set_item_fields(
            stored,
            effect_type=EffectType.ANNOUNCE,
            effect_data={"message": "{user} arrived!", "auto_use": False},
        )
    async with sessions() as session:
        stored = await store_db.get_item(session, GUILD, "VIP Pass")
        assert stored is not None
        assert stored.effect_type == "announce"
        assert stored.effect_data == {"message": "{user} arrived!", "auto_use": False}

    # Stale precheck snapshot aborts consumption cleanly without touching inventory.
    with pytest.raises(StoreError, match="was just updated"):
        async with sessions.begin() as session:
            await store_db.consume_item(
                session,
                GUILD,
                ALICE,
                item_id,
                expected_effect_type="grant_role",
                expected_effect_data={"role_id": "123456", "auto_use": True},
            )

    async with sessions.begin() as session:
        stored = await store_db.get_item(session, GUILD, "VIP Pass", lock=True)
        assert stored is not None
        await store_db.set_item_fields(stored, effect_type=EffectType.NONE, effect_data={})
    async with sessions() as session:
        stored = await store_db.get_item(session, GUILD, "VIP Pass")
        assert stored is not None and stored.effect_type == "none" and stored.effect_data == {}


async def test_get_item_treats_percent_and_underscore_literally(sessions) -> None:
    await _add_item(sessions, name="100% Boost", price=50)
    await _add_item(sessions, name="1000 Boost", price=50)
    async with sessions() as session:
        exact = await store_db.get_item(session, GUILD, "100% boost")
        assert exact is not None and exact.name == "100% Boost"
        missing = await store_db.get_item(session, GUILD, "100_ Boost")
        assert missing is None


async def test_concurrent_consume_last_unit_allows_only_one(sessions) -> None:
    await _grant_cash(sessions, ALICE, 1_000)
    async with sessions.begin() as session:
        item = await store_db.create_item(
            session,
            GUILD,
            name="Airhorn",
            description="",
            price=50,
            stock=None,
            created_by=OWNER,
            effect_type=EffectType.ANNOUNCE,
            effect_data={"message": "{user} HONK!"},
        )
        await session.flush()
        item_id = item.id

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 1)

    async def try_use() -> bool:
        try:
            async with sessions.begin() as session:
                await store_db.consume_item(session, GUILD, ALICE, item_id)
                return True
        except StoreError:
            return False

    results = await asyncio.gather(*(try_use() for _ in range(6)))
    assert results.count(True) == 1
    assert results.count(False) == 5


async def test_disabled_item_already_owned_remains_usable(sessions) -> None:
    await _grant_cash(sessions, ALICE, 500)
    async with sessions.begin() as session:
        item = await store_db.create_item(
            session,
            GUILD,
            name="Legacy Pass",
            description="",
            price=100,
            stock=None,
            created_by=OWNER,
            effect_type=EffectType.ANNOUNCE,
            effect_data={"message": "{user} used legacy item"},
        )
        await session.flush()
        item_id = item.id

    async with sessions.begin() as session:
        await store_db.purchase(session, GUILD, ALICE, item_id, 1)
        stored = await store_db.get_item(session, GUILD, "Legacy Pass")
        await store_db.set_item_fields(stored, enabled=False)

    async with sessions.begin() as session:
        _, _, rem, _ = await store_db.consume_item(session, GUILD, ALICE, item_id)
        assert rem == 0
