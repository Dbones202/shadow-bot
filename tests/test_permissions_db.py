"""PostgreSQL integration tests for delegated capabilities, daily usage locks, and resets.

Skipped unless ``TEST_DATABASE_URL`` is set (executed in GitHub Actions against PostgreSQL 16).
"""

from __future__ import annotations

import asyncio
import os
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import games as game_db
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db.models import (
    AuditEvent,
    CapabilityUsage,
    EconomyAccount,
    GuildSettings,
    LedgerEntry,
)
from shadow_bot.domain.amounts import MAX_AMOUNT
from shadow_bot.domain.permissions import Capability, EffectiveGrant, PermissionLimitError

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 888_000_000_000_000_001
OWNER = 111_000_000_000_000_010
STAFF = 222_000_000_000_000_020
STAFF_B = 222_000_000_000_000_021
PLAYER = 333_000_000_000_000_030
ROLE_A = 500_001
ROLE_B = 500_002


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(
            text(
                "TRUNCATE capability_usage, economy_role_permissions, audit_events, "
                "ledger_entries, game_events, game_participants, games, "
                "economy_accounts, guild_settings CASCADE"
            )
        )
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True))

    yield maker
    await engine.dispose()


async def test_grant_update_list_and_revoke_lifecycle(sessions) -> None:
    async with sessions.begin() as session:
        await permissions_db.grant_capability(
            session,
            GUILD,
            role_id=ROLE_A,
            capability=Capability.CREATE_CURRENCY,
            per_action_limit=500,
            daily_limit=2_000,
            actor_id=OWNER,
            authority="guild_owner",
        )

    # Update limits in place
    async with sessions.begin() as session:
        await permissions_db.grant_capability(
            session,
            GUILD,
            role_id=ROLE_A,
            capability=Capability.CREATE_CURRENCY,
            per_action_limit=1_000,
            daily_limit=5_000,
            actor_id=OWNER,
            authority="guild_owner",
        )

    async with sessions() as session:
        grants = await permissions_db.list_grants(session, GUILD, role_id=ROLE_A)
        assert len(grants) == 1
        assert grants[0].per_action_limit == 1_000
        assert grants[0].daily_limit == 5_000

    async with sessions.begin() as session:
        removed_first = await permissions_db.revoke_capability(
            session,
            GUILD,
            role_id=ROLE_A,
            capability=Capability.CREATE_CURRENCY,
            actor_id=OWNER,
            authority="guild_owner",
        )
        removed_second = await permissions_db.revoke_capability(
            session,
            GUILD,
            role_id=ROLE_A,
            capability=Capability.CREATE_CURRENCY,
            actor_id=OWNER,
            authority="guild_owner",
        )

    assert removed_first is True
    assert removed_second is False

    async with sessions() as session:
        events = (
            (await session.execute(select(AuditEvent).order_by(AuditEvent.created_at)))
            .scalars()
            .all()
        )
        assert [e.event_type for e in events] == [
            "permission_granted",
            "permission_granted",
            "permission_revoked",
        ]


async def test_grant_rejects_invalid_limits(sessions) -> None:
    with pytest.raises(PermissionLimitError):
        async with sessions.begin() as session:
            await permissions_db.grant_capability(
                session,
                GUILD,
                role_id=ROLE_A,
                capability=Capability.CREATE_CURRENCY,
                per_action_limit=2_000,
                daily_limit=1_000,
                actor_id=OWNER,
                authority="guild_owner",
            )


async def test_effective_grants_combine_most_permissive_across_roles(sessions) -> None:
    async with sessions.begin() as session:
        await permissions_db.grant_capability(
            session,
            GUILD,
            role_id=ROLE_A,
            capability=Capability.CREATE_CURRENCY,
            per_action_limit=500,
            daily_limit=3_000,
            actor_id=OWNER,
            authority="guild_owner",
        )
        await permissions_db.grant_capability(
            session,
            GUILD,
            role_id=ROLE_B,
            capability=Capability.CREATE_CURRENCY,
            per_action_limit=1_200,
            daily_limit=2_000,
            actor_id=OWNER,
            authority="guild_owner",
        )
        await permissions_db.grant_capability(
            session,
            GUILD,
            role_id=ROLE_B,
            capability=Capability.VIEW_AUDIT,
            actor_id=OWNER,
            authority="guild_owner",
        )

    async with sessions() as session:
        combined = await permissions_db.effective_grant_for_roles(
            session, GUILD, [ROLE_A, ROLE_B], Capability.CREATE_CURRENCY
        )
        assert combined.allowed is True
        assert combined.per_action_limit == 1_200
        assert combined.daily_limit == 3_000

        all_grants = await permissions_db.effective_grants_for_roles(
            session, GUILD, [ROLE_A, ROLE_B]
        )
        assert set(all_grants) == {Capability.CREATE_CURRENCY, Capability.VIEW_AUDIT}
        assert all_grants[Capability.VIEW_AUDIT].per_action_limit is None


async def test_consume_capability_usage_enforces_daily_and_per_day_buckets(sessions) -> None:
    grant = EffectiveGrant(allowed=True, per_action_limit=600, daily_limit=1_000)
    day1 = date(2026, 12, 6)
    day2 = date(2026, 12, 7)

    # Over per-action limit does not consume daily usage.
    async with sessions.begin() as session:
        res = await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=700,
            grant=grant,
            usage_date=day1,
        )
        assert not res.allowed

    # Two valid calls consume 600 + 400 = 1,000.
    async with sessions.begin() as session:
        r1 = await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=600,
            grant=grant,
            usage_date=day1,
        )
        assert r1.allowed and r1.remaining_daily == 400

    async with sessions.begin() as session:
        r2 = await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=400,
            grant=grant,
            usage_date=day1,
        )
        assert r2.allowed and r2.remaining_daily == 0

    # Any further amount on day 1 is denied.
    async with sessions.begin() as session:
        r3 = await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=1,
            grant=grant,
            usage_date=day1,
        )
        assert not r3.allowed

    # Next local calendar day gets a fresh bucket.
    async with sessions.begin() as session:
        r4 = await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=600,
            grant=grant,
            usage_date=day2,
        )
        assert r4.allowed and r4.remaining_daily == 400


async def test_concurrent_daily_cap_never_overshoots(sessions) -> None:
    """Eight concurrent 300-unit calls against a 1,000 daily cap allow at most three."""
    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)
    today = date(2026, 12, 6)

    # Pre-create account so all workers contend on the capability_usage lock.
    async with sessions.begin() as session:
        await economy.get_or_create_account(session, GUILD, STAFF)

    async def worker() -> bool:
        async with sessions.begin() as session:
            result = await permissions_db.consume_capability_usage(
                session,
                GUILD,
                user_id=STAFF,
                capability=Capability.CREATE_CURRENCY,
                amount=300,
                grant=grant,
                usage_date=today,
            )
            return result.allowed

    outcomes = await asyncio.gather(*(worker() for _ in range(8)))
    assert outcomes.count(True) == 3
    assert outcomes.count(False) == 5

    async with sessions() as session:
        account = await economy.find_account(session, GUILD, STAFF)
        assert account is not None
        used = await permissions_db.get_daily_usage(
            session, account.id, Capability.CREATE_CURRENCY, today
        )
        assert used == 900


async def test_record_denied_audit_and_reset_account_and_departure_cascade(sessions) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=PLAYER,
            amount=800,
            destination="cash",
            authority="guild_owner",
        )
        await economy.grant_currency(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=PLAYER,
            amount=1_500,
            destination="bank",
            authority="guild_owner",
        )
        await permissions_db.record_denied_audit(
            session,
            GUILD,
            event_type="currency_created",
            actor_id=STAFF,
            target_id=PLAYER,
            capability=Capability.CREATE_CURRENCY,
            amount=5_000,
            reason="Amount exceeds daily limit.",
            authority="delegated",
            extra={"destination": "cash"},
        )

    async with sessions.begin() as session:
        account, prev_cash, prev_bank = await economy.reset_account(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=PLAYER,
            authority="guild_owner",
        )
        assert prev_cash == 800
        assert prev_bank == 1_500
        assert account.cash == 0
        assert account.bank == 0

    async with sessions() as session:
        ledger = (
            (
                await session.execute(
                    select(LedgerEntry).where(LedgerEntry.category == "admin_reset")
                )
            )
            .scalars()
            .one()
        )
        assert ledger.cash_delta == -800
        assert ledger.bank_delta == -1_500

        denied = (
            (await session.execute(select(AuditEvent).where(AuditEvent.succeeded.is_(False))))
            .scalars()
            .one()
        )
        assert denied.event_type == "currency_created"
        assert denied.details["amount"] == 5_000

        reset_event = (
            (
                await session.execute(
                    select(AuditEvent).where(AuditEvent.event_type == "account_reset")
                )
            )
            .scalars()
            .one()
        )
        assert reset_event.details["previous_cash"] == 800
        assert reset_event.details["previous_bank"] == 1_500

    # Verify capability_usage cascades when a staff member departs.
    async with sessions.begin() as session:
        await permissions_db.consume_capability_usage(
            session,
            GUILD,
            user_id=STAFF,
            capability=Capability.CREATE_CURRENCY,
            amount=100,
            grant=EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000),
            usage_date=date(2026, 12, 6),
        )
        staff_account = await economy.find_account(session, GUILD, STAFF)
        assert staff_account is not None
        await session.delete(staff_account)

    async with sessions() as session:
        remaining_usage = (await session.execute(select(CapabilityUsage))).scalars().all()
        assert remaining_usage == []
        remaining_player = (
            (await session.execute(select(EconomyAccount).where(EconomyAccount.user_id == PLAYER)))
            .scalars()
            .one()
        )
        assert remaining_player.cash == 0


async def test_cross_target_concurrent_capped_grants_do_not_deadlock(sessions) -> None:
    """Two staff members granting to each other on their first capped grants of the day
    must both commit without PostgreSQL 40P01 deadlock."""
    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)
    today = date(2026, 12, 6)

    async with sessions.begin() as session:
        await economy.get_or_create_account(session, GUILD, STAFF)
        await economy.get_or_create_account(session, GUILD, STAFF_B)

    ready = asyncio.Event()
    arrived = 0

    async def cross_grant(actor: int, target: int) -> None:
        nonlocal arrived
        async with sessions.begin() as session:
            res = await permissions_db.consume_capability_usage(
                session,
                GUILD,
                user_id=actor,
                capability=Capability.CREATE_CURRENCY,
                amount=250,
                grant=grant,
                usage_date=today,
            )
            assert res.allowed
            # Synchronize right after acquiring the actor's FK lock so both
            # transactions simultaneously request the other's balance lock.
            arrived += 1
            if arrived == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=5)
            await economy.grant_currency(
                session,
                GUILD,
                actor_id=actor,
                target_id=target,
                amount=250,
                destination="cash",
                authority="delegated",
            )

    await asyncio.gather(cross_grant(STAFF, STAFF_B), cross_grant(STAFF_B, STAFF))

    async with sessions() as session:
        a = await economy.find_account(session, GUILD, STAFF)
        b = await economy.find_account(session, GUILD, STAFF_B)
        assert a is not None and a.cash == 250
        assert b is not None and b.cash == 250


async def test_concurrent_first_grants_do_not_conflict(sessions) -> None:
    async def do_grant(limit: int) -> None:
        async with sessions.begin() as session:
            await permissions_db.grant_capability(
                session,
                GUILD,
                role_id=ROLE_A,
                capability=Capability.CREATE_CURRENCY,
                per_action_limit=limit,
                daily_limit=limit * 2,
                actor_id=OWNER,
                authority="guild_owner",
            )

    await asyncio.gather(*(do_grant(100 * (i + 1)) for i in range(6)))

    async with sessions() as session:
        grants = await permissions_db.list_grants(session, GUILD, role_id=ROLE_A)
        assert len(grants) == 1
        assert grants[0].capability == Capability.CREATE_CURRENCY.value


async def test_reset_account_handles_combined_balances_above_bigint_max(sessions) -> None:
    async with sessions.begin() as session:
        acc = await economy.get_or_create_account(session, GUILD, PLAYER, lock=True)
        acc.cash = MAX_AMOUNT
        acc.bank = 1

    async with sessions.begin() as session:
        acc, prev_cash, prev_bank = await economy.reset_account(
            session,
            GUILD,
            actor_id=OWNER,
            target_id=PLAYER,
            authority="guild_owner",
        )
        assert prev_cash == MAX_AMOUNT
        assert prev_bank == 1
        assert acc.cash == 0
        assert acc.bank == 0

    async with sessions() as session:
        ledger = (
            (
                await session.execute(
                    select(LedgerEntry).where(LedgerEntry.category == "admin_reset")
                )
            )
            .scalars()
            .one()
        )
        assert ledger.cash_delta == -MAX_AMOUNT
        assert ledger.bank_delta == -1
        assert ledger.attempted_amount is None
        assert ledger.applied_amount is None


async def test_seeded_game_records_authority_in_audit_event(sessions) -> None:
    async with sessions.begin() as session:
        await game_db.create_game(
            session,
            GUILD,
            channel_id=12345,
            created_by=STAFF,
            entry_fee=0,
            seeded_pot=500,
            min_players=3,
            signup_seconds=60,
            round_seconds=15,
            style="standard",
            seed_authority="delegated",
        )

    async with sessions() as session:
        event = (
            (
                await session.execute(
                    select(AuditEvent).where(AuditEvent.event_type == "currency_created")
                )
            )
            .scalars()
            .one()
        )
        assert event.details["reason"] == "hungrygames_seed"
        assert event.details["authority"] == "delegated"
        assert event.details["amount"] == 500
