"""Integration tests for audit & server-event logging against PostgreSQL.

Skipped unless TEST_DATABASE_URL is set — see test_economy_db.py's docstring.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import economy
from shadow_bot.db import logging as logging_db
from shadow_bot.db.member_cleanup import delete_member_economy
from shadow_bot.db.models import AuditEvent, GuildLogSettings, GuildSettings, ServerLogEvent
from shadow_bot.domain.logging import (
    DEFAULT_ENABLED_CATEGORY_VALUES,
    LogCategory,
    MessageContentMode,
    content_for_storage,
)

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD = 888_000_000_000_000_001
OTHER_GUILD = 888_000_000_000_000_002
OWNER = 100_000_000_000_000_001
ALICE = 200_000_000_000_000_002
BOB = 300_000_000_000_000_003
NEW_GUILD = 888_000_000_000_000_003


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(text("TRUNCATE guild_settings CASCADE"))
        session.add_all(
            [
                GuildSettings(guild_id=GUILD, economy_enabled=True),
                GuildSettings(guild_id=OTHER_GUILD, economy_enabled=True),
            ]
        )

    yield maker
    await engine.dispose()


async def test_settings_row_created_with_defaults(sessions) -> None:
    async with sessions.begin() as session:
        settings = await logging_db.get_or_create_log_settings(session, GUILD)

    assert set(settings.enabled_categories) == set(DEFAULT_ENABLED_CATEGORY_VALUES)
    assert settings.category_channels == {}
    assert settings.message_content_mode == MessageContentMode.DATABASE.value
    assert settings.ignored_channel_ids == []
    assert settings.media_log_channel_id is None


async def test_logging_creates_parent_without_enabling_economy_and_cascades_on_delete(
    sessions,
) -> None:
    async with sessions.begin() as session:
        event = await logging_db.insert_server_log_event(
            session, NEW_GUILD, category=LogCategory.MEMBERS, event_type="member_join"
        )
        await logging_db.get_or_create_log_settings(session, NEW_GUILD)
        audit = await logging_db.record_bot_audit_event(
            session, NEW_GUILD, event_type="media_requested", actor_user_id=ALICE
        )

    async with sessions.begin() as session:
        parent = await session.get(GuildSettings, NEW_GUILD)
        assert parent is not None
        assert parent.economy_enabled is False
        await session.execute(delete(GuildSettings).where(GuildSettings.guild_id == NEW_GUILD))

    async with sessions() as session:
        assert await session.get(GuildLogSettings, NEW_GUILD) is None
        assert await session.get(ServerLogEvent, event.id) is None
        assert await session.get(AuditEvent, audit.id) is None


async def test_server_event_stores_content_only_in_database_mode(sessions) -> None:
    payload = {"content": "secret deleted text", "attachments": ["https://cdn.example/a.png"]}

    async with sessions.begin() as session:
        db_row = await logging_db.insert_server_log_event(
            session,
            GUILD,
            category=LogCategory.MESSAGES,
            event_type="message_delete",
            subject_user_id=ALICE,
            channel_id=12345,
            details={"message_id": 1},
            content=content_for_storage(MessageContentMode.DATABASE, payload),
        )
        ch_row = await logging_db.insert_server_log_event(
            session,
            GUILD,
            category=LogCategory.MESSAGES,
            event_type="message_delete",
            subject_user_id=ALICE,
            channel_id=12345,
            details={"message_id": 2},
            content=content_for_storage(MessageContentMode.CHANNEL, payload),
        )

    async with sessions() as session:
        fetched_db = await session.get(ServerLogEvent, db_row.id)
        fetched_ch = await session.get(ServerLogEvent, ch_row.id)
        assert fetched_db is not None and fetched_db.content == payload
        assert fetched_ch is not None and fetched_ch.content is None


async def test_outbox_selects_unposted_oldest_first_and_marks_posted(sessions) -> None:
    async with sessions.begin() as session:
        e1 = await logging_db.record_bot_audit_event(
            session,
            GUILD,
            event_type="media_requested",
            actor_user_id=ALICE,
            details={"title": "A"},
        )
        e2 = await logging_db.record_bot_audit_event(
            session, GUILD, event_type="media_requested", actor_user_id=BOB, details={"title": "B"}
        )
        # PostgreSQL now() is constant within a transaction. Use distinct timestamps
        # to exercise chronological ordering independently of the UUID tie-breaker.
        e1.created_at = datetime(2026, 12, 11, tzinfo=UTC)
        e2.created_at = e1.created_at + timedelta(seconds=1)

    async with sessions.begin() as session:
        claimed = await logging_db.claim_unposted_audit_events(session, limit=25)
        assert [ev.id for ev, _, _ in claimed] == [e1.id, e2.id]
        assert [actor for _, actor, _ in claimed] == [ALICE, BOB]
        marked = await logging_db.mark_audit_events_posted(session, [ev.id for ev, _, _ in claimed])
        assert marked == 2

    async with sessions.begin() as session:
        again = await logging_db.claim_unposted_audit_events(session, limit=25)
        assert again == []


async def test_outbox_concurrent_claim_skips_rows_locked_by_another_worker(sessions) -> None:
    async with sessions.begin() as session:
        event = await logging_db.record_bot_audit_event(
            session, GUILD, event_type="media_requested", actor_user_id=ALICE
        )

    # Concurrent in-flight claim skips locked row.
    async with sessions.begin() as first_worker:
        first_claim = await logging_db.claim_unposted_audit_events(first_worker)
        assert [row.id for row, _, _ in first_claim] == [event.id]
        async with sessions.begin() as second_worker:
            await second_worker.execute(text("SET LOCAL lock_timeout = '1s'"))
            assert await logging_db.claim_unposted_audit_events(second_worker) == []

    # Even after first_worker commits, the committed lease prevents re-claim.
    async with sessions.begin() as third_worker:
        assert await logging_db.claim_unposted_audit_events(third_worker) == []

    # Once the lease expires, the unposted row becomes claimable again.
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE audit_events SET outbox_claimed_until = now() - interval '1 second' "
                "WHERE id = :id"
            ),
            {"id": event.id},
        )

    async with sessions.begin() as fourth_worker:
        reclaimed = await logging_db.claim_unposted_audit_events(fourth_worker)
        assert [row.id for row, _, _ in reclaimed] == [event.id]


async def test_purge_deletes_only_rows_past_retention_cutoffs(sessions) -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    old_server = now - timedelta(days=16)
    fresh_server = now - timedelta(days=14)
    old_audit = now - timedelta(days=366)
    fresh_audit = now - timedelta(days=364)

    async with sessions.begin() as session:
        s_old = ServerLogEvent(
            guild_id=GUILD,
            category="members",
            event_type="member_join",
            subject_user_id=ALICE,
            details={},
            created_at=old_server,
        )
        s_fresh = ServerLogEvent(
            guild_id=GUILD,
            category="members",
            event_type="member_join",
            subject_user_id=BOB,
            details={},
            created_at=fresh_server,
        )
        a_old = AuditEvent(
            guild_id=GUILD,
            event_type="media_requested",
            succeeded=True,
            details={},
            created_at=old_audit,
        )
        a_fresh = AuditEvent(
            guild_id=GUILD,
            event_type="media_requested",
            succeeded=True,
            details={},
            created_at=fresh_audit,
        )
        session.add_all([s_old, s_fresh, a_old, a_fresh])

    async with sessions.begin() as session:
        del_server, del_audit = await logging_db.purge_expired_logs(session, now_utc=now)
        assert del_server == 1
        assert del_audit == 1

    async with sessions() as session:
        remaining_server = (await session.execute(select(ServerLogEvent))).scalars().all()
        remaining_audit = (await session.execute(select(AuditEvent))).scalars().all()
        assert [r.subject_user_id for r in remaining_server] == [BOB]
        assert len(remaining_audit) == 1
        assert remaining_audit[0].created_at == fresh_audit


async def test_member_leave_anonymizes_audit_events_but_keeps_server_log_events(sessions) -> None:
    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=100, destination="cash"
        )
        ev_actor = await logging_db.record_bot_audit_event(
            session,
            GUILD,
            event_type="media_requested",
            actor_user_id=ALICE,
            subject_user_id=BOB,
            details={"title": "Dune", "actor_user_id": str(ALICE)},
        )
        ev_other_guild = await logging_db.record_bot_audit_event(
            session,
            OTHER_GUILD,
            event_type="media_requested",
            actor_user_id=ALICE,
            details={"title": "Dune", "actor_user_id": str(ALICE)},
        )
        srv_ev = await logging_db.insert_server_log_event(
            session,
            GUILD,
            category=LogCategory.MEMBERS,
            event_type="member_leave",
            subject_user_id=ALICE,
            details={"username": "alice"},
        )

    async with sessions.begin() as session:
        await delete_member_economy(session, GUILD, ALICE)

    async with sessions() as session:
        refreshed_actor = await session.get(AuditEvent, ev_actor.id)
        refreshed_other = await session.get(AuditEvent, ev_other_guild.id)
        refreshed_srv = await session.get(ServerLogEvent, srv_ev.id)

        assert refreshed_actor is not None
        assert refreshed_actor.actor_user_id is None
        assert refreshed_actor.subject_user_id == BOB
        assert refreshed_actor.details == {"title": "Dune"}

        assert refreshed_other is not None
        assert refreshed_other.actor_user_id == ALICE
        assert refreshed_other.details["actor_user_id"] == str(ALICE)

        assert refreshed_srv is not None
        assert refreshed_srv.subject_user_id == ALICE


async def test_unified_audit_search_merges_tables_newest_first_with_filters(sessions) -> None:
    now = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)

    async with sessions.begin() as session:
        session.add_all(
            [
                AuditEvent(
                    guild_id=GUILD,
                    actor_user_id=OWNER,
                    subject_user_id=ALICE,
                    event_type="media_requested",
                    succeeded=True,
                    details={"title": "Arrival"},
                    created_at=now - timedelta(hours=3),
                ),
                ServerLogEvent(
                    guild_id=GUILD,
                    category="moderation",
                    event_type="member_kick",
                    actor_user_id=OWNER,
                    subject_user_id=ALICE,
                    details={"reason": "spam"},
                    created_at=now - timedelta(hours=2),
                ),
                ServerLogEvent(
                    guild_id=GUILD,
                    category="messages",
                    event_type="message_delete",
                    actor_user_id=None,
                    subject_user_id=BOB,
                    channel_id=777,
                    details={"message_id": 1},
                    content={"content": "oops"},
                    created_at=now - timedelta(hours=1),
                ),
                ServerLogEvent(
                    guild_id=GUILD,
                    category="members",
                    event_type="member_join",
                    subject_user_id=ALICE,
                    details={},
                    created_at=now - timedelta(days=10),
                ),
            ]
        )

    async with sessions() as session:
        # Default 7-day window merges both tables newest first and excludes 10-day-old row.
        entries, total = await logging_db.search_unified_audit(session, GUILD, days=7, now_utc=now)
        assert total == 3
        assert [e.event_type for e in entries] == [
            "message_delete",
            "member_kick",
            "media_requested",
        ]
        assert entries[0].source == "server_event"
        assert entries[0].content == {"content": "oops"}
        assert entries[2].source == "bot_action"

        # Filter by member (subject_user_id) across both tables.
        alice_rows, alice_total = await logging_db.search_unified_audit(
            session, GUILD, subject_user_id=ALICE, days=7, now_utc=now
        )
        assert alice_total == 2
        assert [e.event_type for e in alice_rows] == ["member_kick", "media_requested"]

        # Filter by category = bot_actions.
        bot_rows, bot_total = await logging_db.search_unified_audit(
            session, GUILD, category="bot_actions", days=7, now_utc=now
        )
        assert bot_total == 1
        assert bot_rows[0].event_type == "media_requested"

        # Filter by actor + event_type.
        kick_rows, kick_total = await logging_db.search_unified_audit(
            session,
            GUILD,
            actor_user_id=OWNER,
            event_type="member_kick",
            days=7,
            now_utc=now,
        )
        assert kick_total == 1
        assert kick_rows[0].subject_user_id == ALICE


async def test_concurrent_logging_setters_do_not_lose_updates(sessions) -> None:
    import asyncio

    async def set_members_channel() -> None:
        async with sessions.begin() as session:
            await logging_db.set_category_channel(session, GUILD, LogCategory.MEMBERS, 111)

    async def set_messages_channel() -> None:
        async with sessions.begin() as session:
            await logging_db.set_category_channel(session, GUILD, LogCategory.MESSAGES, 222)

    async def ignore_one() -> None:
        async with sessions.begin() as session:
            await logging_db.add_ignored_channel(session, GUILD, 333)

    async def ignore_two() -> None:
        async with sessions.begin() as session:
            await logging_db.add_ignored_channel(session, GUILD, 444)

    await asyncio.gather(set_members_channel(), set_messages_channel(), ignore_one(), ignore_two())

    async with sessions() as session:
        settings = await logging_db.get_log_settings(session, GUILD)
        assert settings is not None
        assert settings.category_channels["members"] == 111
        assert settings.category_channels["messages"] == 222
        assert set(settings.ignored_channel_ids) == {333, 444}


async def test_search_unified_audit_actor_filter_matches_metadata_fallback(sessions) -> None:
    now = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)
    async with sessions.begin() as session:
        session.add_all(
            [
                AuditEvent(
                    guild_id=GUILD,
                    actor_account_id=None,
                    actor_user_id=None,
                    event_type="currency_created",
                    succeeded=True,
                    details={"actor_user_id": str(OWNER), "amount": 50},
                    created_at=now - timedelta(minutes=5),
                ),
                AuditEvent(
                    guild_id=GUILD,
                    actor_account_id=None,
                    actor_user_id=None,
                    event_type="currency_created",
                    succeeded=True,
                    details={"actor_user_id": "not-a-number", "amount": 10},
                    created_at=now - timedelta(minutes=4),
                ),
                AuditEvent(
                    guild_id=GUILD,
                    actor_account_id=None,
                    actor_user_id=None,
                    event_type="currency_created",
                    succeeded=True,
                    details={"actor_user_id": "9999999999999999999", "amount": 20},
                    created_at=now - timedelta(minutes=3),
                ),
                AuditEvent(
                    guild_id=GUILD,
                    actor_account_id=None,
                    actor_user_id=None,
                    event_type="currency_created",
                    succeeded=True,
                    details={"actor_user_id": "99999999999999999999999", "amount": 30},
                    created_at=now - timedelta(minutes=2),
                ),
            ]
        )

    async with sessions() as session:
        entries, total = await logging_db.search_unified_audit(
            session, GUILD, category="bot_actions", actor_user_id=OWNER, days=7, now_utc=now
        )
        assert total == 1
        assert entries[0].actor_user_id == OWNER
        assert entries[0].details["amount"] == 50

        # Unfiltered search must also succeed without BigInt overflow on oversized values.
        all_entries, all_total = await logging_db.search_unified_audit(
            session, GUILD, category="bot_actions", days=7, now_utc=now
        )
        assert all_total == 4
        oversized_entries = [e for e in all_entries if e.details["amount"] in {20, 30}]
        assert len(oversized_entries) == 2
        assert all(e.actor_user_id is None for e in oversized_entries)


async def test_store_purchase_and_use_create_bot_action_audit_events(sessions) -> None:
    from shadow_bot.db import store as store_db

    async with sessions.begin() as session:
        await economy.grant_currency(
            session, GUILD, actor_id=OWNER, target_id=ALICE, amount=500, destination="cash"
        )
        item = await store_db.create_item(
            session,
            GUILD,
            name="Megaphone",
            description="Announce something",
            price=100,
            stock=5,
            created_by=OWNER,
            effect_type="announce",
            effect_data={"message": "{user} says hi"},
        )
        await session.flush()
        await store_db.purchase(session, GUILD, ALICE, item.id, 1)
        await store_db.consume_item(session, GUILD, ALICE, item.id, quantity=1)

    async with sessions() as session:
        rows = (
            (
                await session.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.guild_id == GUILD,
                        AuditEvent.event_type.in_(["store_purchase", "store_use"]),
                    )
                    .order_by(AuditEvent.event_type.asc())
                )
            )
            .scalars()
            .all()
        )
        assert [r.event_type for r in rows] == ["store_purchase", "store_use"]
        assert all(r.actor_user_id == ALICE and r.posted_at is None for r in rows)


async def test_record_server_event_recovers_after_parent_guild_settings_deleted(sessions) -> None:
    from types import SimpleNamespace

    from shadow_bot.services.audit_log import AuditLogService

    fake_bot = SimpleNamespace(
        database=SimpleNamespace(sessions=sessions),
        get_channel=lambda _cid: None,
    )
    service = AuditLogService(fake_bot)  # type: ignore[arg-type]
    guild = SimpleNamespace(id=NEW_GUILD)

    # First event creates parent guild_settings + guild_log_settings and caches NEW_GUILD.
    assert (
        await service.record_server_event(
            guild, LogCategory.MEMBERS, "member_join", subject_id=ALICE
        )
        is True
    )
    assert NEW_GUILD in service._ensured_guilds

    # Delete parent row out-of-band so the cached _ensured_guilds entry is now stale.
    async with sessions.begin() as session:
        await session.execute(delete(GuildSettings).where(GuildSettings.guild_id == NEW_GUILD))

    # Next insert hits FK 23503, re-ensures parent rows, retries once, and succeeds.
    assert (
        await service.record_server_event(guild, LogCategory.MEMBERS, "member_join", subject_id=BOB)
        is True
    )

    async with sessions() as session:
        rows = (
            (
                await session.execute(
                    select(ServerLogEvent).where(ServerLogEvent.guild_id == NEW_GUILD)
                )
            )
            .scalars()
            .all()
        )
        assert [r.subject_user_id for r in rows] == [BOB]


async def test_stale_worker_cannot_renew_a_lease_another_worker_reclaimed(sessions) -> None:
    """Regression: a worker whose lease expired mid-send must not send its old batch."""
    async with sessions.begin() as session:
        event = await logging_db.record_bot_audit_event(
            session, GUILD, event_type="media_requested", actor_user_id=ALICE
        )

    async with sessions.begin() as worker_a:
        [(claimed_a, _, _)] = await logging_db.claim_unposted_audit_events(worker_a)
        lease_a = claimed_a.outbox_claimed_until
    assert lease_a is not None

    # Worker A stalls; its lease expires and worker B reclaims the event.
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE audit_events SET outbox_claimed_until = now() - interval '1 second' "
                "WHERE id = :id"
            ),
            {"id": event.id},
        )
    async with sessions.begin() as worker_b:
        [(claimed_b, _, _)] = await logging_db.claim_unposted_audit_events(worker_b)
        lease_b = claimed_b.outbox_claimed_until

    # A's stale lease no longer matches, so A must skip; B's lease renews.
    async with sessions.begin() as worker_a:
        assert await logging_db.renew_audit_event_lease(worker_a, event.id, lease_a) is None
    async with sessions.begin() as worker_b:
        assert await logging_db.renew_audit_event_lease(worker_b, event.id, lease_b) is not None

    # Once posted, no lease can be renewed.
    async with sessions.begin() as session:
        await logging_db.mark_audit_events_posted(session, [event.id])
    async with sessions.begin() as worker_b:
        assert await logging_db.renew_audit_event_lease(worker_b, event.id, lease_b) is None


async def test_content_mode_for_insert_reads_the_committed_mode(sessions) -> None:
    """Regression (D2): the insert path sees the committed mode, not a cached snapshot."""
    async with sessions.begin() as session:
        assert await logging_db.read_content_mode_for_insert(session, NEW_GUILD) is None
        await logging_db.get_or_create_log_settings(session, GUILD)
        assert (
            await logging_db.read_content_mode_for_insert(session, GUILD)
            is MessageContentMode.DATABASE
        )

    async with sessions.begin() as session:
        await logging_db.set_content_mode(session, GUILD, MessageContentMode.CHANNEL)

    async with sessions.begin() as session:
        assert (
            await logging_db.read_content_mode_for_insert(session, GUILD)
            is MessageContentMode.CHANNEL
        )
