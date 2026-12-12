"""Integration tests for ticketing against PostgreSQL (v0.20.0).

Skipped unless TEST_DATABASE_URL is set — see test_logging_db.py's docstring.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.member_cleanup import delete_member_economy
from shadow_bot.db.models import AuditEvent, GuildSettings, Ticket, TicketSettings
from shadow_bot.domain.tickets import TicketCloseKind, TicketStatus

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 777_000_000_000_000_001
ALICE = 200_000_000_000_000_101
BOB = 200_000_000_000_000_102
MOD = 200_000_000_000_000_103
MANAGE_ROLE = 300_000_000_000_000_101


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(text("TRUNCATE guild_settings CASCADE"))
        session.add(GuildSettings(guild_id=GUILD, economy_enabled=True))

    yield maker
    await engine.dispose()


async def test_concurrent_number_allocation_is_unique(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="help",
            label="Help",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )

    async def _open_one(channel_id: int) -> int:
        async with sessions.begin() as s:
            ticket = await tickets_db.allocate_and_create_ticket(
                s,
                guild_id=GUILD,
                type_id=ttype.id,
                channel_id=channel_id,
                opener_user_id=ALICE,
            )
            return ticket.number

    numbers = await asyncio.gather(*[_open_one(9000 + i) for i in range(8)])
    assert sorted(numbers) == list(range(1, 9))


async def test_max_open_per_user_count_and_closed_ignored(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="help",
            label="Help",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        t1 = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=1001, opener_user_id=ALICE
        )
        t2 = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=1002, opener_user_id=ALICE
        )
        await tickets_db.mark_ticket_closed(session, t2.id, close_reason="done")

    async with sessions() as session:
        assert await tickets_db.count_open_tickets_for_user(session, GUILD, ttype.id, ALICE) == 1
        assert await tickets_db.count_open_tickets_for_user(session, GUILD, ttype.id, BOB) == 0
        assert (await tickets_db.get_ticket(session, t1.id)).status == TicketStatus.OPEN.value


async def test_open_to_closing_transition_has_single_winner(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="help",
            label="Help",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=2001, opener_user_id=ALICE
        )

    async def _try_close(actor: int) -> bool:
        async with sessions.begin() as s:
            won = await tickets_db.transition_open_to_closing(
                s, ticket.id, closed_by_user_id=actor, close_reason=f"by {actor}"
            )
            return won is not None

    results = await asyncio.gather(_try_close(ALICE), _try_close(MOD), _try_close(BOB))
    assert results.count(True) == 1
    assert results.count(False) == 2


async def test_type_with_open_tickets_cannot_be_deleted(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="relations",
            label="Member Relations",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=3001, opener_user_id=ALICE
        )

    async with sessions.begin() as session:
        ok, msg = await tickets_db.delete_ticket_type(session, GUILD, "relations")
    assert ok is False
    assert "open ticket" in msg.lower()


async def test_purge_and_member_leave_anonymization_of_closed_tickets(sessions) -> None:
    now = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)
    old_closed = now - timedelta(days=400)
    recent_closed = now - timedelta(days=10)

    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="help",
            label="Help",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        t_open = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=4001, opener_user_id=ALICE
        )
        t_recent = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=4002, opener_user_id=ALICE
        )
        await tickets_db.add_ticket_member(session, t_recent.id, BOB)
        await tickets_db.mark_ticket_closed(
            session, t_recent.id, closed_at=recent_closed, closed_by_user_id=ALICE
        )

        t_old = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=4003, opener_user_id=BOB
        )
        await tickets_db.mark_ticket_closed(
            session, t_old.id, closed_at=old_closed, closed_by_user_id=MOD
        )

    # Member leave anonymizes ALICE on CLOSED tickets only (open ticket untouched per Q7).
    async with sessions.begin() as session:
        await delete_member_economy(session, GUILD, ALICE)
        await delete_member_economy(session, GUILD, BOB)

    async with sessions() as session:
        open_row = await session.get(Ticket, t_open.id)
        recent_row = await session.get(Ticket, t_recent.id)
        assert open_row is not None and open_row.opener_user_id == ALICE
        assert recent_row is not None
        assert recent_row.opener_user_id is None
        assert recent_row.closed_by_user_id is None
        assert BOB not in recent_row.added_user_ids

    # Retention purge deletes closed tickets older than 365 days, keeps recent & open.
    async with sessions.begin() as session:
        purged = await tickets_db.purge_expired_closed_tickets(session, now_utc=now)
    assert purged == 1

    async with sessions() as session:
        remaining_ids = set((await session.execute(select(Ticket.id))).scalars().all())
    assert t_old.id not in remaining_ids
    assert t_open.id in remaining_ids
    assert t_recent.id in remaining_ids


async def test_closing_fencing_fresh_claim_and_audit_idempotency(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="claim",
            label="Claim",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=5001, opener_user_id=ALICE
        )
        closing = await tickets_db.transition_open_to_closing(
            session,
            ticket.id,
            closed_by_user_id=MOD,
            close_reason="done",
            close_kind=TicketCloseKind.MANUAL.value,
            lease_seconds=120,
        )
        assert closing is not None
        assert closing.close_claim_token is not None
        assert closing.close_claimed_until is not None
        assert closing.overwrites_dirty is True
        token1 = closing.close_claim_token
        wrong_token = uuid.uuid4()

    # A second worker cannot claim while the lease is live.
    async with sessions.begin() as session:
        assert await tickets_db.claim_closing_ticket(session, ticket.id) is None

    # Wrong token updates 0 rows across every fenced operation.
    async with sessions.begin() as session:
        assert await tickets_db.renew_closing_ticket_claim(session, ticket.id, wrong_token) is None
        assert (
            await tickets_db.append_transcript_message_id(session, ticket.id, wrong_token, 8001)
            is False
        )
        assert (
            await tickets_db.clear_transcript_message_ids(session, ticket.id, wrong_token) is False
        )
        assert (
            await tickets_db.mark_transcript_complete(
                session, ticket.id, wrong_token, "https://discord.com/channels/1/2/3"
            )
            is False
        )
        assert (
            await tickets_db.record_close_audit_once(
                session,
                ticket.id,
                wrong_token,
                guild_id=GUILD,
                event_type="ticket_closed",
                actor_user_id=MOD,
                subject_user_id=ALICE,
                details={"ticket_id": str(ticket.id)},
            )
            is False
        )
        assert await tickets_db.revert_closing_to_open(session, ticket.id, wrong_token) is None
        assert (
            await tickets_db.mark_ticket_closed(session, ticket.id, claim_token=wrong_token) is None
        )

    # Correct token renews, appends partial id, clears it, then completes transcript & audits once.
    url = "https://discord.com/channels/777/8001/9001"
    async with sessions.begin() as session:
        renewed = await tickets_db.renew_closing_ticket_claim(session, ticket.id, token1)
        assert renewed is not None and renewed.close_claim_token == token1
        assert (
            await tickets_db.append_transcript_message_id(session, ticket.id, token1, 8001) is True
        )
        assert await tickets_db.clear_transcript_message_ids(session, ticket.id, token1) is True
        assert (
            await tickets_db.mark_transcript_complete(
                session, ticket.id, token1, url, last_message_id=9001
            )
            is True
        )
        # Once transcript_complete is True, revert_closing_to_open and only_if_open close fail.
        assert await tickets_db.revert_closing_to_open(session, ticket.id, token1) is None
        assert (
            await tickets_db.mark_ticket_closed(
                session, ticket.id, close_reason="channel deleted manually", only_if_open=True
            )
            is None
        )
        # Audit is idempotent: first call writes 1 event, second call returns False.
        assert (
            await tickets_db.record_close_audit_once(
                session,
                ticket.id,
                token1,
                guild_id=GUILD,
                event_type="ticket_closed",
                actor_user_id=MOD,
                subject_user_id=ALICE,
                details={"ticket_id": str(ticket.id), "transcript_url": url},
            )
            is True
        )
        assert (
            await tickets_db.record_close_audit_once(
                session,
                ticket.id,
                token1,
                guild_id=GUILD,
                event_type="ticket_closed",
                actor_user_id=MOD,
                subject_user_id=ALICE,
                details={"ticket_id": str(ticket.id), "transcript_url": url},
            )
            is False
        )

    # Verify exactly 1 audit event was written.
    async with sessions() as session:
        audit_count = (
            await session.execute(
                select(func.count(AuditEvent.id)).where(
                    AuditEvent.guild_id == GUILD,
                    AuditEvent.event_type == "ticket_closed",
                )
            )
        ).scalar_one()
        assert int(audit_count) == 1

    # Releasing the claim lets another worker claim and receive the FULL FRESH ROW.
    async with sessions.begin() as session:
        assert await tickets_db.release_closing_ticket_claim(session, ticket.id, token1) is True
    async with sessions.begin() as session:
        reclaimed = await tickets_db.claim_closing_ticket(session, ticket.id)
        assert reclaimed is not None
        assert reclaimed.close_claim_token is not None
        assert reclaimed.close_claim_token != token1
        assert reclaimed.transcript_complete is True
        assert reclaimed.transcript_message_url == url
        assert reclaimed.transcript_message_ids == [9001]
        assert reclaimed.close_audited_at is not None

        # Old token cannot finalize; new token finalizes to closed.
        assert await tickets_db.mark_ticket_closed(session, ticket.id, claim_token=token1) is None
        closed = await tickets_db.mark_ticket_closed(
            session, ticket.id, claim_token=reclaimed.close_claim_token
        )
        assert closed is not None
        assert closed.status == TicketStatus.CLOSED.value
        assert closed.transcript_message_url == url
        assert closed.close_claim_token is None
        assert closed.close_claimed_until is None
        assert closed.overwrites_dirty is False


async def test_dirty_flag_conditional_clear_and_member_refused_while_closing(sessions) -> None:
    async with sessions.begin() as session:
        await tickets_db.set_setup_transcript_channel(session, GUILD, 8888)
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="dirty",
            label="Dirty",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=5099, opener_user_id=ALICE
        )

    # Adding a member marks overwrites_dirty=True and bumps overwrites_version to 1.
    async with sessions.begin() as session:
        row, changed = await tickets_db.add_ticket_member(session, ticket.id, BOB)
        assert row is not None and changed is True
        assert row.overwrites_dirty is True
        v1 = row.overwrites_version

    # A concurrent manage-role change bumps overwrites_version to 2.
    async with sessions.begin() as session:
        await tickets_db.update_type_roles(
            session, GUILD, "dirty", target="manage", action="add", role_id=MANAGE_ROLE + 1
        )

    # Conditional clear with stale v1 must NOT clear overwrites_dirty.
    async with sessions.begin() as session:
        assert await tickets_db.clear_ticket_overwrites_dirty(session, ticket.id, v1) is False
        fresh = await tickets_db.get_ticket(session, ticket.id)
        assert fresh is not None and fresh.overwrites_dirty is True
        v2 = fresh.overwrites_version
        assert v2 > v1
        assert await tickets_db.clear_ticket_overwrites_dirty(session, ticket.id, v2) is True

    # Transcript dirty flag conditional clear behaves the same way.
    async with sessions.begin() as session:
        assert await tickets_db.mark_transcript_overwrites_dirty(session, GUILD) is True
        s1 = await session.get(TicketSettings, GUILD)
        assert s1 is not None and s1.transcript_overwrites_dirty is True
        tv1 = s1.transcript_overwrites_version
        assert await tickets_db.mark_transcript_overwrites_dirty(session, GUILD) is True
        assert await tickets_db.clear_transcript_overwrites_dirty(session, GUILD, tv1) is False
        assert await tickets_db.clear_transcript_overwrites_dirty(session, GUILD, tv1 + 1) is True

    # Transitioning to closing causes add_ticket_member to refuse.
    async with sessions.begin() as session:
        closing = await tickets_db.transition_open_to_closing(
            session, ticket.id, closed_by_user_id=MOD, close_reason="closing now"
        )
        assert closing is not None
        row, changed = await tickets_db.add_ticket_member(session, ticket.id, MOD)
        assert row is None and changed is False


async def test_conditional_inactivity_updates_respect_last_activity_cutoff(sessions) -> None:
    t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    fresh = t0 + timedelta(hours=23)
    cutoff_warn = t0 + timedelta(hours=18)
    cutoff_close = t0 + timedelta(hours=12)

    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="inact",
            label="Inactivity",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=6001, opener_user_id=ALICE
        )
        await tickets_db.touch_ticket_activity(session, 6001, now_utc=fresh)
        # Touching with an older timestamp must not move last_activity_at backwards.
        await tickets_db.touch_ticket_activity(session, 6001, now_utc=t0)

    async with sessions.begin() as session:
        # Fresh activity is newer than both cutoffs -> warn and close must both be rejected.
        assert (
            await tickets_db.mark_inactivity_warned(
                session, ticket.id, now_utc=fresh, last_activity_cutoff=cutoff_warn
            )
            is False
        )
        assert (
            await tickets_db.transition_open_to_closing(
                session,
                ticket.id,
                closed_by_user_id=None,
                close_reason="auto",
                last_activity_cutoff=cutoff_close,
            )
            is None
        )
        # With cutoff >= fresh, warn succeeds and then close succeeds.
        assert (
            await tickets_db.mark_inactivity_warned(
                session, ticket.id, now_utc=fresh, last_activity_cutoff=fresh
            )
            is True
        )
        closed_transition = await tickets_db.transition_open_to_closing(
            session,
            ticket.id,
            closed_by_user_id=None,
            close_reason="auto",
            last_activity_cutoff=fresh,
        )
        assert closed_transition is not None


async def test_add_ticket_member_enforces_ten_member_cap(sessions) -> None:
    from shadow_bot.domain.tickets import TicketMemberLimitError

    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="cap",
            label="Cap",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=7001, opener_user_id=ALICE
        )
        for uid in range(1001, 1011):
            row, changed = await tickets_db.add_ticket_member(session, ticket.id, uid)
            assert row is not None and changed is True
        # Duplicate of an existing member is a no-op (not an error).
        row, changed = await tickets_db.add_ticket_member(session, ticket.id, 1001)
        assert row is not None and changed is False
        # 11th distinct member raises TicketMemberLimitError.
        with pytest.raises(TicketMemberLimitError):
            await tickets_db.add_ticket_member(session, ticket.id, 1011)


async def test_expired_lease_with_matching_token_fails_renew_and_partial_id_removal(
    sessions,
) -> None:
    """Renew requires close_claimed_until > now(), even with a matching token (P2)."""
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="lease",
            label="Lease",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=8001, opener_user_id=ALICE
        )
        closing = await tickets_db.transition_open_to_closing(
            session,
            ticket.id,
            closed_by_user_id=MOD,
            close_reason="done",
            lease_seconds=120,
        )
        assert closing is not None and closing.close_claim_token is not None
        token = closing.close_claim_token

        # Persist channel_id on first batch and append two partial message IDs.
        assert (
            await tickets_db.append_transcript_message_id(
                session, ticket.id, token, 9101, channel_id=88001
            )
            is True
        )
        assert (
            await tickets_db.append_transcript_message_id(
                session, ticket.id, token, 9102, channel_id=99999
            )
            is True
        )
        refreshed = await tickets_db.get_ticket(session, ticket.id)
        assert refreshed is not None
        # First batch channel_id is preserved by coalesce.
        assert refreshed.transcript_channel_id_used == 88001
        assert refreshed.transcript_message_ids == [9101, 9102]

        # Removing one deleted ID keeps the remaining ID intact.
        assert (
            await tickets_db.remove_transcript_message_id(session, ticket.id, token, 9101) is True
        )
        refreshed2 = await tickets_db.get_ticket(session, ticket.id)
        assert refreshed2 is not None
        assert refreshed2.transcript_message_ids == [9102]
        assert refreshed2.transcript_channel_id_used == 88001

        # Expire the lease while keeping the matching close_claim_token.
        await session.execute(
            text(
                "UPDATE tickets SET close_claimed_until = now() - interval '5 seconds' "
                "WHERE id = :tid"
            ),
            {"tid": ticket.id},
        )
        # Renew MUST fail when close_claimed_until <= now(), even with matching token!
        assert await tickets_db.renew_closing_ticket_claim(session, ticket.id, token) is None


async def test_rollback_keeps_partial_upload_channel_while_ids_remain(sessions) -> None:
    async with sessions.begin() as session:
        ttype = await tickets_db.create_ticket_type(
            session,
            GUILD,
            key="partial",
            label="Partial",
            manage_role_ids=[MANAGE_ROLE],
            enabled=True,
        )
        ticket = await tickets_db.allocate_and_create_ticket(
            session, guild_id=GUILD, type_id=ttype.id, channel_id=8101, opener_user_id=ALICE
        )
        closing = await tickets_db.transition_open_to_closing(
            session,
            ticket.id,
            closed_by_user_id=MOD,
            close_reason="done",
            transcript_required=True,
        )
        assert closing is not None and closing.transcript_required is True
        token = closing.close_claim_token
        assert await tickets_db.append_transcript_message_id(
            session, ticket.id, token, 9201, channel_id=77001
        )
        reverted = await tickets_db.revert_closing_to_open(session, ticket.id, token)
        assert reverted is not None
        assert reverted.transcript_message_ids == [9201]
        assert reverted.transcript_channel_id_used == 77001
        # Sticky: the requirement survives rollback and a later close with the
        # rule turned off still requires the transcript.
        assert reverted.transcript_required is True
        again = await tickets_db.transition_open_to_closing(
            session,
            ticket.id,
            closed_by_user_id=None,
            close_reason="inactive",
            transcript_required=False,
        )
        assert again is not None and again.transcript_required is True
