"""Pure, service (mocked Discord), and permission tests for ticketing (v0.20.0)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from shadow_bot.cogs.permissions import CAPABILITY_CHOICES, PermissionsCog
from shadow_bot.cogs.tickets import TicketsCog
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.history import AuditRow, format_audit_line
from shadow_bot.domain.logging import (
    ALL_EVENT_TYPES,
    BOT_ACTION_NEW_EVENT_TYPES,
    DEFAULT_CURRENCY_STYLE,
)
from shadow_bot.domain.permissions import (
    CAPABILITY_DESCRIPTIONS,
    CAPABILITY_LABELS,
    LIMITED_CAPABILITIES,
    Capability,
)
from shadow_bot.domain.tickets import (
    BOT_ALLOW_PERMS,
    DEFAULT_MAX_OPEN_PER_USER,
    DEFAULT_OPENER_CAN_CLOSE,
    DEFAULT_REQUIRE_CLOSE_REASON,
    DEFAULT_TRANSCRIPTS_ENABLED,
    DEFAULT_WELCOME_MESSAGE,
    MANAGER_ALLOW_PERMS,
    OPENER_ALLOW_PERMS,
    InactivityAction,
    TicketRuleLayer,
    TicketStatus,
    TicketValidationError,
    TranscriptAttachment,
    TranscriptMessage,
    build_ticket_overwrite_plan,
    build_transcript_summary_spec,
    can_close_ticket,
    can_manage_ticket,
    can_open_ticket,
    evaluate_inactivity,
    format_file_size,
    format_ticket_channel_name,
    parse_rule_value,
    render_transcript,
    resolve_rules,
    validate_type_key,
)
from shadow_bot.services.tickets import TicketService

# --- Pure domain tests -------------------------------------------------------


def test_key_validation_accepts_valid_slugs_and_rejects_invalid() -> None:
    assert validate_type_key("help") == "help"
    assert validate_type_key("  Member-Relations ") == "member-relations"
    assert validate_type_key("ab") == "ab"
    assert validate_type_key("a" * 20) == "a" * 20
    assert validate_type_key("tier-2-support") == "tier-2-support"

    for bad in ("", "a", "a" * 21, "-help", "help-", "bad_key", "has space", "no!bang"):
        with pytest.raises(TicketValidationError):
            validate_type_key(bad)


def test_channel_name_formatting() -> None:
    assert format_ticket_channel_name("help", 1) == "help-0001"
    assert format_ticket_channel_name("help", 42) == "help-0042"
    assert format_ticket_channel_name("relations", 12345) == "relations-12345"

    with pytest.raises(TicketValidationError):
        format_ticket_channel_name("help", 0)
    with pytest.raises(TicketValidationError):
        format_ticket_channel_name("help", -3)


def test_rule_resolution_precedence() -> None:
    # Built-in defaults when nothing is configured.
    builtin = resolve_rules()
    assert builtin.max_open_per_user == DEFAULT_MAX_OPEN_PER_USER
    assert builtin.opener_can_close is DEFAULT_OPENER_CAN_CLOSE
    assert builtin.require_close_reason is DEFAULT_REQUIRE_CLOSE_REASON
    assert builtin.inactivity_close_hours is None
    assert builtin.transcripts_enabled is DEFAULT_TRANSCRIPTS_ENABLED
    assert builtin.transcript_channel_id is None
    assert builtin.dm_transcript_to_opener is False
    assert builtin.welcome_message == DEFAULT_WELCOME_MESSAGE

    # Server defaults override built-ins.
    srv = TicketRuleLayer(
        max_open_per_user=3,
        opener_can_close=False,
        inactivity_close_hours=48,
        transcript_channel_id=999,
        welcome_message="Server welcome",
    )
    resolved_srv = resolve_rules(srv)
    assert resolved_srv.max_open_per_user == 3
    assert resolved_srv.opener_can_close is False
    assert resolved_srv.inactivity_close_hours == 48
    assert resolved_srv.transcript_channel_id == 999
    assert resolved_srv.welcome_message == "Server welcome"

    # Per-type overrides win over server defaults; None inherits; 0 disables inactivity.
    ovr = TicketRuleLayer(
        max_open_per_user=0,
        inactivity_close_hours=0,
        transcript_channel_id=777,
    )
    resolved_ovr = resolve_rules(srv, ovr)
    assert resolved_ovr.max_open_per_user == 0
    assert resolved_ovr.opener_can_close is False  # inherited from server
    assert resolved_ovr.inactivity_close_hours is None  # explicitly disabled by 0
    assert resolved_ovr.transcript_channel_id == 777
    assert resolved_ovr.welcome_message == "Server welcome"  # inherited


def test_parse_rule_value_and_inherit() -> None:
    assert parse_rule_value("max_open_per_user", "3", is_override=False) == 3
    assert parse_rule_value("max_open_per_user", "unlimited", is_override=False) == 0
    assert parse_rule_value("max_open_per_user", "inherit", is_override=True) is None
    assert parse_rule_value("opener_can_close", "false", is_override=False) is False
    assert parse_rule_value("inactivity_close_hours", "24h", is_override=False) == 24
    assert parse_rule_value("inactivity_close_hours", "off", is_override=False) is None
    assert parse_rule_value("inactivity_close_hours", "off", is_override=True) == 0
    assert parse_rule_value("transcript_channel_id", "<#123456>", is_override=False) == 123456
    assert parse_rule_value("welcome_message", "Hello there!", is_override=True) == "Hello there!"

    with pytest.raises(TicketValidationError):
        parse_rule_value("max_open_per_user", "-1", is_override=False)
    with pytest.raises(TicketValidationError):
        parse_rule_value("welcome_message", "x" * 1001, is_override=False)


def test_overwrite_plan_exact_visibility() -> None:
    plan = build_ticket_overwrite_plan(
        guild_id=100,
        bot_user_id=999,
        opener_user_id=200,
        manage_role_ids=[301, 302, 301, 100],  # duplicate + @everyone ignored
        added_user_ids=[401, 200, 401],  # duplicate + opener ignored
    )
    by_key = {(e.target_kind, e.target_id): e for e in plan.entries}
    assert by_key[("everyone", 100)].deny == frozenset({"view_channel"})
    assert by_key[("everyone", 100)].allow == frozenset()
    assert by_key[("bot", 999)].allow == BOT_ALLOW_PERMS
    assert by_key[("role", 301)].allow == MANAGER_ALLOW_PERMS
    assert by_key[("role", 302)].allow == MANAGER_ALLOW_PERMS
    assert ("role", 100) not in by_key
    assert by_key[("member", 200)].allow == OPENER_ALLOW_PERMS
    assert by_key[("member", 401)].allow == OPENER_ALLOW_PERMS
    assert len(plan.entries) == 6


def test_transcript_rendering_attachments_embeds_empty_and_truncation() -> None:
    opened = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    closed = datetime(2026, 12, 11, 11, 0, 0, tzinfo=UTC)

    # 0 messages.
    empty = render_transcript(
        ticket_name="help-0001",
        type_label="Help",
        guild_name="Crimson Kaos",
        opener_label="Alice (10)",
        closer_label="Mod (20)",
        opened_at=opened,
        closed_at=closed,
        reason="Resolved",
        messages=[],
    )
    assert "Ticket Transcript: #help-0001" in empty
    assert "(No messages in this ticket.)" in empty
    assert "Messages: 0" in empty

    # Messages with attachments (name + size only) and embed titles.
    msgs = [
        TranscriptMessage(
            created_at=opened + timedelta(minutes=1),
            author_name="Alice",
            author_id=10,
            content="Here is my screenshot",
            attachments=(TranscriptAttachment(filename="proof.png", size=2048),),
            embed_titles=("Ticket Details",),
        ),
        TranscriptMessage(
            created_at=opened + timedelta(minutes=5),
            author_name="Mod",
            author_id=20,
            content="Thanks, all fixed!",
        ),
    ]
    full = render_transcript(
        ticket_name="help-0002",
        type_label="Help",
        guild_name="Crimson Kaos",
        opener_label="Alice (10)",
        closer_label="Mod (20)",
        opened_at=opened,
        closed_at=closed,
        reason="Fixed",
        messages=msgs,
    )
    assert "[2026-12-11 10:01:00 UTC] Alice (10): Here is my screenshot" in full
    assert "  [attachment] proof.png (2.0 KB)" in full
    assert "  [embed] Ticket Details" in full
    assert "https://" not in full  # No CDN URLs emitted (Q4).
    assert format_file_size(512) == "512 B"
    assert format_file_size(1024 * 1024 * 3) == "3.0 MB"

    # Long content truncation respects max_bytes.
    huge_msgs = [
        TranscriptMessage(
            created_at=opened + timedelta(seconds=i),
            author_name="Alice",
            author_id=10,
            content="A" * 500,
        )
        for i in range(50)
    ]
    capped = render_transcript(
        ticket_name="help-0003",
        type_label="Help",
        guild_name="Crimson Kaos",
        opener_label="Alice (10)",
        closer_label="Mod (20)",
        opened_at=opened,
        closed_at=closed,
        reason=None,
        messages=huge_msgs,
        max_bytes=2000,
    )
    assert len(capped.encode("utf-8")) <= 2000
    assert "Transcript truncated" in capped

    summary = build_transcript_summary_spec(
        ticket_name="help-0002",
        type_label="Help",
        number=2,
        opener_user_id=10,
        closer_user_id=20,
        opened_at=opened,
        closed_at=closed,
        reason="Fixed",
        message_count=2,
    )
    assert "help-0002" in summary.title
    assert any(name == "Reason" and val == "Fixed" for name, val, _ in summary.fields)


def test_inactivity_thresholds() -> None:
    t0 = datetime(2026, 12, 11, 0, 0, 0, tzinfo=UTC)
    assert evaluate_inactivity(t0, t0 + timedelta(hours=100), None) is InactivityAction.NONE
    assert evaluate_inactivity(t0, t0 + timedelta(hours=17), 24) is InactivityAction.NONE
    assert evaluate_inactivity(t0, t0 + timedelta(hours=18), 24) is InactivityAction.WARN
    assert (
        evaluate_inactivity(t0, t0 + timedelta(hours=19), 24, already_warned=True)
        is InactivityAction.NONE
    )
    assert (
        evaluate_inactivity(t0, t0 + timedelta(hours=24), 24, already_warned=True)
        is InactivityAction.CLOSE
    )


def test_ticket_audit_events_registered_and_formatted() -> None:
    expected = {
        "ticket_opened",
        "ticket_closed",
        "ticket_member_added",
        "ticket_member_removed",
        "ticket_config_changed",
        "ticket_auto_closed",
    }
    assert expected.issubset(set(BOT_ACTION_NEW_EVENT_TYPES))
    assert expected.issubset(set(ALL_EVENT_TYPES))

    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    line_open = format_audit_line(
        AuditRow(
            "ticket_opened", True, {"ticket_name": "help-0001", "channel_id": 55}, now, 10, 10
        ),
        DEFAULT_CURRENCY_STYLE,
    )
    assert "Ticket opened" in line_open and "help-0001" in line_open

    line_close = format_audit_line(
        AuditRow(
            "ticket_closed",
            True,
            {"ticket_name": "help-0001", "no_transcript": True, "reason": "done"},
            now,
            20,
            10,
        ),
        DEFAULT_CURRENCY_STYLE,
    )
    assert "Ticket closed" in line_close and "no transcript" in line_close

    line_auto = format_audit_line(
        AuditRow(
            "ticket_auto_closed",
            True,
            {"ticket_name": "help-0001", "transcript_url": "https://discord.com/channels/1/2/3"},
            now,
            None,
            10,
        ),
        DEFAULT_CURRENCY_STYLE,
    )
    assert "Ticket auto-closed" in line_auto and "transcript" in line_auto


# --- Permission tests --------------------------------------------------------


def test_manage_tickets_capability_registered_and_non_currency() -> None:
    assert Capability.MANAGE_TICKETS == "manage_tickets"
    assert Capability.MANAGE_TICKETS in CAPABILITY_LABELS
    assert Capability.MANAGE_TICKETS in CAPABILITY_DESCRIPTIONS
    assert Capability.MANAGE_TICKETS not in LIMITED_CAPABILITIES
    assert any(c.value == "manage_tickets" for c in CAPABILITY_CHOICES)
    # v0.15.0 rule: no default_permissions on command groups.
    assert TicketsCog.tickets_group.default_permissions is None
    assert TicketsCog.ticket_group.default_permissions is None


@pytest.mark.asyncio
async def test_permissions_grant_rejects_numeric_limits_for_manage_tickets() -> None:
    bot = MagicMock()
    cog = PermissionsCog(bot)
    cog._authorise = AsyncMock(return_value=(MagicMock(), Authority.GUILD_OWNER))  # type: ignore[method-assign]

    interaction = MagicMock()
    interaction.guild_id = 100
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    role = MagicMock()
    role.is_default.return_value = False
    role.id = 555

    choice = discord.app_commands.Choice(name="Manage tickets", value="manage_tickets")
    await cog.grant.callback(
        cog, interaction, role, choice, per_action_limit="100", daily_limit=None
    )

    interaction.response.send_message.assert_awaited_once()
    msg = interaction.response.send_message.call_args.args[0]
    assert "do not support numeric limits" in msg.lower() or "limits" in msg.lower()


def test_access_rules_and_mid_ticket_role_removal() -> None:
    assert can_open_ticket([], []) is True  # empty open_role_ids => @everyone
    assert can_open_ticket([1], [2]) is False
    assert can_open_ticket([1, 2], [2]) is True

    assert can_manage_ticket([1], [2]) is False
    assert can_manage_ticket([2], [2]) is True
    assert can_manage_ticket([], [2], is_guild_owner=True) is True

    # Non-manager cannot close.
    assert (
        can_close_ticket(
            user_id=99,
            member_role_ids=[1],
            opener_user_id=10,
            manage_role_ids=[2],
            opener_can_close=True,
        )
        is False
    )
    # Opener close rule honoured.
    assert (
        can_close_ticket(
            user_id=10,
            member_role_ids=[],
            opener_user_id=10,
            manage_role_ids=[2],
            opener_can_close=True,
        )
        is True
    )
    assert (
        can_close_ticket(
            user_id=10,
            member_role_ids=[],
            opener_user_id=10,
            manage_role_ids=[2],
            opener_can_close=False,
        )
        is False
    )
    # Role removed mid-ticket loses close rights immediately.
    assert (
        can_close_ticket(
            user_id=50,
            member_role_ids=[2],
            opener_user_id=10,
            manage_role_ids=[2],
            opener_can_close=True,
        )
        is True
    )
    assert (
        can_close_ticket(
            user_id=50,
            member_role_ids=[],
            opener_user_id=10,
            manage_role_ids=[2],
            opener_can_close=True,
        )
        is False
    )


# --- Mocked Discord service tests -------------------------------------------


def _make_fake_bot() -> MagicMock:
    bot = MagicMock()
    bot.user = SimpleNamespace(id=999)

    @asynccontextmanager
    async def _ctx():
        yield MagicMock()

    sessions = MagicMock(side_effect=_ctx)
    sessions.begin = MagicMock(side_effect=_ctx)
    bot.database.sessions = sessions
    return bot


def _make_ticket_obj(
    *,
    status: str = TicketStatus.OPEN.value,
    channel_id: int = 5001,
    opener_user_id: int | None = 10,
    last_activity_at: datetime | None = None,
    inactivity_warned_at: datetime | None = None,
    welcome_message_id: int | None = 7001,
) -> SimpleNamespace:
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        guild_id=100,
        type_id=uuid.uuid4(),
        number=1,
        channel_id=channel_id,
        welcome_message_id=welcome_message_id,
        opener_user_id=opener_user_id,
        added_user_ids=[],
        status=status,
        opened_at=now - timedelta(hours=2),
        last_activity_at=last_activity_at or (now - timedelta(hours=1)),
        inactivity_warned_at=inactivity_warned_at,
        closed_at=None,
        closed_by_user_id=None,
        close_reason=None,
        transcript_message_url=None,
    )


def _make_type_obj(
    type_id: uuid.UUID, *, manage_role_ids: list[int] | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        id=type_id,
        guild_id=100,
        key="help",
        label="Help",
        emoji=None,
        description="",
        parent_category_id=None,
        open_role_ids=[],
        manage_role_ids=manage_role_ids if manage_role_ids is not None else [20],
        next_number=1,
        enabled=True,
        max_open_per_user=None,
        opener_can_close=None,
        require_close_reason=None,
        inactivity_close_hours=None,
        transcripts_enabled=None,
        transcript_channel_id=None,
        dm_transcript_to_opener=None,
        welcome_message=None,
    )


def _make_settings_obj(
    *,
    transcript_channel_id: int | None = 8001,
    inactivity_close_hours: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        guild_id=100,
        max_open_per_user=1,
        opener_can_close=True,
        require_close_reason=False,
        inactivity_close_hours=inactivity_close_hours,
        transcripts_enabled=True,
        transcript_channel_id=transcript_channel_id,
        dm_transcript_to_opener=False,
        welcome_message=None,
    )


@pytest.mark.asyncio
async def test_failed_transcript_keeps_channel_and_reopens_ticket() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj()
    ttype = _make_type_obj(ticket.type_id)
    settings = _make_settings_obj(transcript_channel_id=8001)

    ticket_channel = MagicMock(spec=discord.TextChannel)
    ticket_channel.id = ticket.channel_id
    ticket_channel.delete = AsyncMock()

    async def _empty_history(*args, **kwargs):
        if False:
            yield None

    ticket_channel.history = _empty_history

    transcript_channel = MagicMock(spec=discord.TextChannel)
    transcript_channel.id = 8001
    fake_resp = MagicMock(status=500, reason="Internal Server Error")
    transcript_channel.send = AsyncMock(side_effect=discord.HTTPException(fake_resp, "boom"))

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "Crimson Kaos"
    guild.owner_id = 1
    guild.get_channel.side_effect = lambda cid: (
        ticket_channel if cid == ticket.channel_id else transcript_channel
    )

    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.transition_open_to_closing",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.revert_closing_to_open", AsyncMock()
        ) as revert_mock,
    ):
        res = await service.close_ticket(
            guild,
            ticket.id,
            actor_user_id=20,
            actor_role_ids=[20],
            reason="done",
        )

    assert res.ok is False
    assert "kept open" in res.message.lower()
    revert_mock.assert_awaited_once()
    ticket_channel.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_resumes_closing_ticket() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value)
    ttype = _make_type_obj(ticket.type_id)
    settings = _make_settings_obj(transcript_channel_id=8001)

    ticket_channel = MagicMock(spec=discord.TextChannel)
    ticket_channel.id = ticket.channel_id
    ticket_channel.delete = AsyncMock()

    async def _empty_history(*args, **kwargs):
        if False:
            yield None

    ticket_channel.history = _empty_history

    transcript_channel = MagicMock(spec=discord.TextChannel)
    transcript_channel.id = 8001
    transcript_channel.send = AsyncMock(
        return_value=SimpleNamespace(jump_url="https://discord.com/channels/100/8001/9001")
    )

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "Crimson Kaos"
    guild.get_channel.side_effect = lambda cid: (
        ticket_channel if cid == ticket.channel_id else transcript_channel
    )
    bot.get_guild.return_value = guild

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(return_value=[(ticket, ttype, settings)]),
        ),
        patch("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", AsyncMock()) as closed_m,
        patch(
            "shadow_bot.services.tickets.logging_db.record_bot_audit_event", AsyncMock()
        ) as audit_m,
    ):
        stats = await service.run_recovery_tick()

    assert stats["resumed"] == 1
    transcript_channel.send.assert_awaited_once()
    ticket_channel.delete.assert_awaited_once()
    closed_m.assert_awaited_once()
    audit_m.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_marks_manually_deleted_channel_closed() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(status=TicketStatus.OPEN.value)
    ttype = _make_type_obj(ticket.type_id)
    settings = _make_settings_obj()

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.get_channel.return_value = None
    fake_404 = MagicMock(status=404, reason="Not Found")
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(fake_404, "unknown channel"))
    bot.get_guild.return_value = guild

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(return_value=[(ticket, ttype, settings)]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", AsyncMock()) as closed_m,
        patch("shadow_bot.services.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        stats = await service.run_recovery_tick()

    assert stats["deleted"] == 1
    closed_m.assert_awaited_once()
    assert closed_m.call_args.kwargs["close_reason"] == "channel deleted manually"


@pytest.mark.asyncio
async def test_recovery_inactivity_warn_at_75_and_close_at_100() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    now = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)
    ticket_warn = _make_ticket_obj(
        channel_id=5001,
        last_activity_at=now - timedelta(hours=18, minutes=5),  # > 75% of 24h
        inactivity_warned_at=None,
    )
    ticket_close = _make_ticket_obj(
        channel_id=5002,
        last_activity_at=now - timedelta(hours=25),  # > 100% of 24h
        inactivity_warned_at=now - timedelta(hours=6),
    )
    ttype = _make_type_obj(ticket_warn.type_id)
    ticket_close.type_id = ttype.id
    settings = _make_settings_obj(inactivity_close_hours=24)

    ch_warn = MagicMock(spec=discord.TextChannel)
    ch_warn.id = 5001
    ch_warn.send = AsyncMock()
    ch_close = MagicMock(spec=discord.TextChannel)
    ch_close.id = 5002

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.get_channel.side_effect = lambda cid: ch_warn if cid == 5001 else ch_close
    bot.get_guild.return_value = guild

    service.close_ticket = AsyncMock(return_value=SimpleNamespace(ok=True))  # type: ignore[method-assign]

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(
                return_value=[(ticket_warn, ttype, settings), (ticket_close, ttype, settings)]
            ),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.mark_inactivity_warned",
            AsyncMock(return_value=True),
        ) as warn_db,
    ):
        stats = await service.run_recovery_tick(now_utc=now)

    assert stats["warned"] == 1
    assert stats["auto_closed"] == 1
    warn_db.assert_awaited_once()
    ch_warn.send.assert_awaited_once()
    service.close_ticket.assert_awaited_once()
    assert service.close_ticket.call_args.kwargs["auto_close"] is True


@pytest.mark.asyncio
async def test_activity_tracking_throttled_per_minute() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot, activity_throttle_seconds=60.0)
    service._open_channel_ids = {5001}

    with patch(
        "shadow_bot.services.tickets.tickets_db.touch_ticket_activity",
        AsyncMock(return_value=True),
    ) as touch_m:
        # Non-ticket channel: 0 DB writes.
        assert await service.record_activity(9999, now_mono=100.0) is False
        # First message in ticket channel: 1 DB write.
        assert await service.record_activity(5001, now_mono=100.0) is True
        # Message 30s later: throttled.
        assert await service.record_activity(5001, now_mono=130.0) is False
        # Message 61s later: writes again.
        assert await service.record_activity(5001, now_mono=161.0) is True

    assert touch_m.await_count == 2


@pytest.mark.asyncio
async def test_opener_left_keeps_ticket_open_and_updates_welcome_embed() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(status=TicketStatus.OPEN.value, welcome_message_id=7001)
    ttype = _make_type_obj(ticket.type_id)
    settings = _make_settings_obj()

    welcome_msg = MagicMock()
    welcome_msg.edit = AsyncMock()

    ticket_channel = MagicMock(spec=discord.TextChannel)
    ticket_channel.id = ticket.channel_id
    ticket_channel.fetch_message = AsyncMock(return_value=welcome_msg)

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.get_channel.return_value = ticket_channel
    bot.get_guild.return_value = guild

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_open_tickets_by_opener",
            AsyncMock(return_value=[ticket]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type",
            AsyncMock(return_value=ttype),
        ),
    ):
        updated = await service.handle_opener_left(100, 10)

    assert updated == 1
    welcome_msg.edit.assert_awaited_once()
    edited_embed = welcome_msg.edit.call_args.kwargs["embed"]
    assert any("opener left" in f.value.lower() for f in edited_embed.fields)


@pytest.mark.asyncio
async def test_open_ticket_welcome_pings_only_manage_roles() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[20, 21])
    settings = _make_settings_obj()

    created_channel = MagicMock(spec=discord.TextChannel)
    created_channel.id = 6001
    created_channel.mention = "<#6001>"
    created_channel.send = AsyncMock(return_value=SimpleNamespace(id=7777))

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.owner_id = 1
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.me.guild_permissions = discord.Permissions(
        manage_channels=True, manage_roles=True, attach_files=True
    )
    guild.get_role.side_effect = lambda rid: MagicMock(spec=discord.Role, id=rid)
    guild.get_member.side_effect = lambda uid: MagicMock(spec=discord.Member, id=uid)
    guild.create_text_channel = AsyncMock(return_value=created_channel)

    member = MagicMock(spec=discord.Member)
    member.id = 10
    member.roles = []

    fake_ticket = _make_ticket_obj(channel_id=6001)

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.count_open_tickets_for_user",
            AsyncMock(return_value=0),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.allocate_ticket_number",
            AsyncMock(return_value=1),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.insert_ticket",
            AsyncMock(return_value=fake_ticket),
        ),
        patch("shadow_bot.services.tickets.logging_db.record_bot_audit_event", AsyncMock()),
        patch("shadow_bot.services.tickets.tickets_db.set_ticket_welcome_message_id", AsyncMock()),
    ):
        res = await service.open_ticket(guild, member, ttype.id)

    assert res.ok is True
    created_channel.send.assert_awaited_once()
    call_kw = created_channel.send.call_args.kwargs
    allowed: discord.AllowedMentions = call_kw["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.users is False
    assert {obj.id for obj in allowed.roles} == {20, 21}


def test_migration_0011_chain_and_callables() -> None:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0011_ticketing.py"
    spec = importlib.util.spec_from_file_location("mig_0011", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0011_ticketing"
    assert mod.down_revision == "0010_audit_logging"
    assert callable(mod.upgrade)
    assert callable(mod.downgrade)


@pytest.fixture
def closing_ticket_recovery(monkeypatch):
    bot = _make_fake_bot()
    ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value)
    ticket_type = _make_type_obj(ticket.type_id)
    settings = _make_settings_obj()
    channel = MagicMock(spec=discord.TextChannel, id=ticket.channel_id)
    transcript = MagicMock(spec=discord.TextChannel, id=settings.transcript_channel_id)
    transcript_url = "https://discord.com/channels/100/8001/9001"
    transcript.send.return_value = SimpleNamespace(jump_url=transcript_url)
    guild = MagicMock(spec=discord.Guild, id=ticket.guild_id)
    guild.name = "Test guild"
    guild.get_channel.side_effect = {channel.id: channel, transcript.id: transcript}.get
    bot.get_guild.return_value = guild

    mark_closed = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
        AsyncMock(return_value=[(ticket, ticket_type, settings)]),
    )
    monkeypatch.setattr("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", mark_closed)
    monkeypatch.setattr("shadow_bot.services.tickets.logging_db.record_bot_audit_event", audit)
    return SimpleNamespace(
        service=TicketService(bot),
        ticket=ticket,
        guild=guild,
        channel=channel,
        transcript=transcript,
        transcript_url=transcript_url,
        mark_closed=mark_closed,
        audit=audit,
    )


@pytest.mark.parametrize(
    "delete_fails",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.xfail(
                strict=True, raises=AssertionError, reason="A failed delete marks the ticket closed"
            ),
        ),
    ],
    ids=["complete-history-before-delete", "delete-failure-remains-retryable"],
)
async def test_recovery_transcript_and_close_order(closing_ticket_recovery, delete_fails):
    flow = closing_ticket_recovery
    effects = []
    transcript_files = []

    async def history(*, limit, oldest_first):
        assert limit is None and oldest_first is True
        for number in range(101):
            yield SimpleNamespace(
                author=SimpleNamespace(display_name="Member", id=10),
                created_at=flow.ticket.opened_at + timedelta(seconds=number),
                content=f"message {number:03d}",
            )

    async def upload(*, file, **kwargs):
        effects.append("upload")
        transcript_files.append(file.fp.read().decode("utf-8"))
        return SimpleNamespace(jump_url=flow.transcript_url)

    async def delete(**kwargs):
        effects.append("delete")
        if delete_fails:
            response = MagicMock(status=403, reason="Forbidden")
            raise discord.Forbidden(response, "Missing permissions")

    flow.channel.history = history
    flow.transcript.send.side_effect = upload
    flow.audit.side_effect = lambda *args, **kwargs: effects.append("audit")
    flow.channel.delete.side_effect = delete
    flow.mark_closed.side_effect = lambda *args, **kwargs: effects.append("closed")

    stats = await flow.service.run_recovery_tick()

    assert effects[:3] == ["upload", "audit", "delete"]
    assert len(transcript_files) == 1
    message_lines = [line for line in transcript_files[0].splitlines() if "(10): message " in line]
    assert [line.rsplit("message ", 1)[1] for line in message_lines] == [
        f"{number:03d}" for number in range(101)
    ]
    if delete_fails:
        assert stats["resumed"] == 0
        flow.mark_closed.assert_not_awaited()
    else:
        assert stats["resumed"] == 1
        assert effects == ["upload", "audit", "delete", "closed"]
        assert flow.mark_closed.call_args.kwargs["transcript_message_url"] == flow.transcript_url


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="A transient channel lookup failure marks it closed"
)
async def test_recovery_retries_transient_ticket_channel_lookup(closing_ticket_recovery):
    flow = closing_ticket_recovery
    flow.guild.get_channel.return_value = None
    flow.guild.get_channel.side_effect = None
    response = MagicMock(status=503, reason="Service unavailable")
    flow.guild.fetch_channel.side_effect = discord.HTTPException(response, "Try again later")

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 0
    flow.mark_closed.assert_not_awaited()
    flow.audit.assert_not_awaited()


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="Two recovery workers can finish the same ticket"
)
async def test_recovery_workers_do_not_both_publish_transcripts(closing_ticket_recovery):
    flow = closing_ticket_recovery
    other_worker = TicketService(flow.service.bot)
    history_reads = 0

    async def history(**kwargs):
        nonlocal history_reads
        history_reads += 1
        if history_reads == 1:
            await other_worker.run_recovery_tick()
        yield SimpleNamespace(content="Support message", created_at=flow.ticket.opened_at)

    flow.channel.history = history

    await flow.service.run_recovery_tick()

    flow.transcript.send.assert_awaited_once()
    flow.audit.assert_awaited_once()
    flow.channel.delete.assert_awaited_once()
