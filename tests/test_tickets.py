"""Pure, service (mocked Discord), and permission tests for ticketing (v0.20.0)."""

from __future__ import annotations

import asyncio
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
    render_transcript_parts,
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

    # Long content splits into multiple parts without truncating any message.
    huge_msgs = [
        TranscriptMessage(
            created_at=opened + timedelta(seconds=i),
            author_name="Alice",
            author_id=10,
            content=f"msg-{i:03d}-" + ("A" * 400),
        )
        for i in range(25)
    ]
    parts = render_transcript_parts(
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
    assert len(parts) > 1
    assert all(len(p.encode("utf-8")) <= 2000 for p in parts)
    combined = "\n".join(parts)
    for i in range(25):
        assert f"msg-{i:03d}-" in combined
    assert "truncated" not in combined.lower()

    # Intent-disabled note in header.
    no_intent = render_transcript_parts(
        ticket_name="help-0004",
        type_label="Help",
        guild_name="Crimson Kaos",
        opener_label="Alice (10)",
        closer_label="Mod (20)",
        opened_at=opened,
        closed_at=closed,
        reason=None,
        messages=[],
        message_content_unavailable=True,
    )
    assert "message content unavailable (intent disabled)" in no_intent[0]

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
        close_kind=None,
        transcript_message_url=None,
        transcript_message_ids=[],
        transcript_complete=False,
        transcript_required=None,
        close_audited_at=None,
        close_claim_token=None,
        close_claimed_until=None,
        overwrites_dirty=False,
        overwrites_version=0,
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
    transcripts_enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        guild_id=100,
        max_open_per_user=1,
        opener_can_close=True,
        require_close_reason=False,
        inactivity_close_hours=inactivity_close_hours,
        transcripts_enabled=transcripts_enabled,
        transcript_channel_id=transcript_channel_id,
        setup_transcript_channel_id=None,
        dm_transcript_to_opener=False,
        welcome_message=None,
        panel_channel_id=None,
        panel_message_ids=[],
        transcript_overwrites_dirty=False,
        transcript_overwrites_version=0,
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
    ticket_channel.overwrites = {}
    ticket_channel.set_permissions = AsyncMock()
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
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.get_role.return_value = MagicMock(spec=discord.Role, id=20)
    guild.get_member.return_value = MagicMock(spec=discord.Member, id=10)
    guild.get_channel.side_effect = lambda cid: (
        ticket_channel if cid == ticket.channel_id else transcript_channel
    )

    claim_token = uuid.uuid4()

    async def _transition(_session, tid, **kwargs):
        ticket.status = TicketStatus.CLOSING.value
        ticket.close_claim_token = claim_token
        ticket.close_kind = kwargs.get("close_kind", "manual")
        ticket.overwrites_dirty = True
        ticket.overwrites_version += 1
        return ticket

    revert_mock = AsyncMock(return_value=ticket)
    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.services.tickets.tickets_db.transition_open_to_closing", _transition),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty",
            AsyncMock(return_value=True),
        ),
        patch("shadow_bot.services.tickets.tickets_db.revert_closing_to_open", revert_mock),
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
    assert revert_mock.call_args.args[2] == claim_token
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
    ticket_channel.overwrites = {}
    ticket_channel.set_permissions = AsyncMock()
    ticket_channel.delete = AsyncMock()

    async def _empty_history(*args, **kwargs):
        if False:
            yield None

    ticket_channel.history = _empty_history

    transcript_channel = MagicMock(spec=discord.TextChannel)
    transcript_channel.id = 8001
    transcript_channel.send = AsyncMock(
        return_value=SimpleNamespace(id=9001, jump_url="https://discord.com/channels/100/8001/9001")
    )

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "Crimson Kaos"
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.get_role.return_value = MagicMock(spec=discord.Role, id=20)
    guild.get_member.return_value = MagicMock(spec=discord.Member, id=10)
    guild.get_channel.side_effect = lambda cid: (
        ticket_channel if cid == ticket.channel_id else transcript_channel
    )
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    bot.get_guild.return_value = guild

    claim_token = uuid.uuid4()

    async def _claim(_session, tid, *, lease_seconds=120):
        ticket.close_claim_token = claim_token
        ticket.close_claimed_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        return ticket

    closed_m = AsyncMock(return_value=ticket)
    audit_m = AsyncMock(return_value=True)
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_dirty_transcript_settings",
            AsyncMock(return_value=[]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(return_value=[(ticket, ttype, settings)]),
        ),
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.claim_closing_ticket", _claim),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty",
            AsyncMock(return_value=True),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.mark_transcript_complete",
            AsyncMock(return_value=True),
        ),
        patch("shadow_bot.services.tickets.tickets_db.record_close_audit_once", audit_m),
        patch("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", closed_m),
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
    channel.overwrites = {}
    channel.set_permissions = AsyncMock()
    transcript = MagicMock(spec=discord.TextChannel, id=settings.transcript_channel_id)
    transcript_url = "https://discord.com/channels/100/8001/9001"
    transcript.send.return_value = SimpleNamespace(id=9001, jump_url=transcript_url)
    guild = MagicMock(spec=discord.Guild, id=ticket.guild_id)
    guild.name = "Test guild"
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.get_role.side_effect = lambda rid: MagicMock(spec=discord.Role, id=rid)
    guild.get_member.side_effect = lambda uid: MagicMock(spec=discord.Member, id=uid)
    guild.get_channel.side_effect = {channel.id: channel, transcript.id: transcript}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    bot.get_guild.return_value = guild

    mark_closed = AsyncMock()
    audit = AsyncMock()
    mark_complete = AsyncMock()
    release_claim = AsyncMock()
    append_msg = AsyncMock()
    clear_msgs = AsyncMock()

    async def _claim(_session, tid, *, lease_seconds=120):
        now_utc = datetime.now(UTC)
        if tid != ticket.id or ticket.status != TicketStatus.CLOSING.value:
            return None
        if ticket.close_claimed_until is not None and ticket.close_claimed_until > now_utc:
            return None
        ticket.close_claim_token = uuid.uuid4()
        ticket.close_claimed_until = now_utc + timedelta(seconds=lease_seconds)
        return ticket

    async def _renew(_session, tid, claim_token, *, lease_seconds=120):
        if (
            tid != ticket.id
            or ticket.status != TicketStatus.CLOSING.value
            or ticket.close_claim_token != claim_token
        ):
            return None
        ticket.close_claimed_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        return ticket

    async def _release(_session, tid, claim_token):
        if tid == ticket.id and ticket.close_claim_token == claim_token:
            ticket.close_claimed_until = None
            ticket.close_claim_token = None
            await release_claim(tid)
            return True
        return False

    async def _append_msg(_session, tid, claim_token, msg_id, *, channel_id=None):
        if tid != ticket.id or ticket.close_claim_token != claim_token:
            return False
        ticket.transcript_message_ids = [*ticket.transcript_message_ids, msg_id]
        if channel_id is not None and getattr(ticket, "transcript_channel_id_used", None) is None:
            ticket.transcript_channel_id_used = channel_id
        await append_msg(tid, msg_id)
        return True

    async def _remove_msg(_session, tid, claim_token, msg_id):
        if (
            tid != ticket.id
            or ticket.close_claim_token != claim_token
            or ticket.transcript_complete
        ):
            return False
        ticket.transcript_message_ids = [m for m in ticket.transcript_message_ids if m != msg_id]
        return True

    async def _clear_msgs(_session, tid, claim_token):
        if (
            tid != ticket.id
            or ticket.close_claim_token != claim_token
            or ticket.transcript_complete
        ):
            return False
        ticket.transcript_message_ids = []
        ticket.transcript_channel_id_used = None
        await clear_msgs(tid)
        return True

    async def _mark_complete(
        _session, tid, claim_token, url, *, last_message_id=None, channel_id=None
    ):
        if tid != ticket.id or ticket.close_claim_token != claim_token:
            return False
        if last_message_id is not None:
            ticket.transcript_message_ids = [*ticket.transcript_message_ids, last_message_id]
        if channel_id is not None and getattr(ticket, "transcript_channel_id_used", None) is None:
            ticket.transcript_channel_id_used = channel_id
        ticket.transcript_complete = True
        ticket.transcript_message_url = url
        await mark_complete(tid, url)
        return True

    async def _record_audit_once(_session, tid, claim_token, **kwargs):
        if (
            tid != ticket.id
            or ticket.close_claim_token != claim_token
            or ticket.close_audited_at is not None
        ):
            return False
        ticket.close_audited_at = kwargs.get("audited_at") or datetime.now(UTC)
        await audit(**kwargs)
        return True

    async def _mark_closed(_session, tid, **kwargs):
        token = kwargs.get("claim_token")
        if token is not None and ticket.close_claim_token != token:
            return None
        ticket.status = TicketStatus.CLOSED.value
        ticket.close_claim_token = None
        ticket.close_claimed_until = None
        await mark_closed(_session, tid, **kwargs)
        return ticket

    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.list_dirty_transcript_settings",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
        AsyncMock(return_value=[(ticket, ticket_type, settings)]),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.get_ticket_type",
        AsyncMock(return_value=ticket_type),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr("shadow_bot.services.tickets.tickets_db.claim_closing_ticket", _claim)
    monkeypatch.setattr("shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim", _renew)
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.release_closing_ticket_claim", _release
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.append_transcript_message_id", _append_msg
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.remove_transcript_message_id", _remove_msg
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.clear_transcript_message_ids", _clear_msgs
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.mark_transcript_complete", _mark_complete
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.record_close_audit_once", _record_audit_once
    )
    monkeypatch.setattr("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", _mark_closed)
    return SimpleNamespace(
        service=TicketService(bot),
        ticket=ticket,
        ticket_type=ticket_type,
        settings=settings,
        guild=guild,
        channel=channel,
        transcript=transcript,
        transcript_url=transcript_url,
        mark_closed=mark_closed,
        audit=audit,
        mark_complete=mark_complete,
        release_claim=release_claim,
        append_msg=append_msg,
        clear_msgs=clear_msgs,
    )


@pytest.mark.parametrize(
    "delete_fails",
    [False, True],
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


# --- Fix round 1 regression & feature tests (items 1-10) ---------------------


@pytest.mark.asyncio
async def test_delete_failure_persists_transcript_url_and_retry_skips_reupload(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery

    async def history(*, limit, oldest_first):
        yield SimpleNamespace(
            author=SimpleNamespace(display_name="Alice", id=10),
            created_at=flow.ticket.opened_at,
            content="hello",
        )

    flow.channel.history = history
    response = MagicMock(status=503, reason="Service Unavailable")
    flow.channel.delete.side_effect = [
        discord.HTTPException(response, "try again"),
        None,
    ]

    # Tick 1: posts transcript, persists URL, fails delete -> stays closing & retryable.
    stats1 = await flow.service.run_recovery_tick()
    assert stats1["resumed"] == 0
    assert flow.ticket.transcript_message_url == flow.transcript_url
    assert flow.ticket.transcript_complete is True
    flow.mark_complete.assert_awaited_once_with(flow.ticket.id, flow.transcript_url)
    flow.mark_closed.assert_not_awaited()
    flow.release_claim.assert_awaited_once()

    # Tick 2: transcript_complete already persisted -> skips upload/audit, deletes, marks closed.
    stats2 = await flow.service.run_recovery_tick()
    assert stats2["resumed"] == 1
    flow.transcript.send.assert_awaited_once()
    flow.audit.assert_awaited_once()
    assert flow.channel.delete.await_count == 2
    flow.mark_closed.assert_awaited_once()
    assert flow.mark_closed.call_args.kwargs["transcript_message_url"] == flow.transcript_url


@pytest.mark.asyncio
async def test_handle_channel_deleted_does_not_overwrite_closing_or_transcript_url() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    closing_ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value)
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=closing_ticket),
        ),
        patch("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", AsyncMock()) as mark_m,
    ):
        assert await service.handle_channel_deleted(closing_ticket.channel_id) is False
        mark_m.assert_not_awaited()

    ticket_with_transcript = _make_ticket_obj(status=TicketStatus.OPEN.value)
    ticket_with_transcript.transcript_complete = True
    ticket_with_transcript.transcript_message_url = "https://discord.com/channels/100/8001/9001"
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=ticket_with_transcript),
        ),
        patch("shadow_bot.services.tickets.tickets_db.mark_ticket_closed", AsyncMock()) as mark_m,
    ):
        assert await service.handle_channel_deleted(ticket_with_transcript.channel_id) is False
        mark_m.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_locks_channel_readonly_and_restores_on_failure() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(opener_user_id=10)
    ticket.added_user_ids = [11]
    ttype = _make_type_obj(ticket.type_id, manage_role_ids=[20])
    settings = _make_settings_obj(transcript_channel_id=8001)

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    mgr_role = MagicMock(spec=discord.Role, id=20)
    opener_member = MagicMock(spec=discord.Member, id=10)
    added_member = MagicMock(spec=discord.Member, id=11)
    prev_overwrite = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True, attach_files=True
    )
    everyone_ow = discord.PermissionOverwrite(view_channel=False)
    bot_ow = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
        embed_links=True,
        manage_channels=True,
        manage_messages=True,
        manage_permissions=True,
    )
    mgr_ow = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
        manage_messages=True,
    )

    events: list[str] = []
    ticket_channel = MagicMock(spec=discord.TextChannel)
    ticket_channel.id = ticket.channel_id
    ticket_channel.overwrites = {
        everyone: everyone_ow,
        bot_member: bot_ow,
        mgr_role: mgr_ow,
        opener_member: prev_overwrite,
        added_member: prev_overwrite,
    }

    async def _set_perms(target, *, overwrite=None, **kwargs):
        ticket_channel.overwrites[target] = overwrite
        events.append(f"perm:{target.id}:send={overwrite.send_messages if overwrite else None}")

    async def _history(**kwargs):
        events.append("history")
        if False:
            yield None

    ticket_channel.set_permissions = AsyncMock(side_effect=_set_perms)
    ticket_channel.history = _history
    ticket_channel.delete = AsyncMock()

    transcript_channel = MagicMock(spec=discord.TextChannel)
    transcript_channel.id = 8001
    fake_resp = MagicMock(status=500, reason="Internal Server Error")
    transcript_channel.send = AsyncMock(side_effect=discord.HTTPException(fake_resp, "boom"))

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "Test"
    guild.owner_id = 1
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_role.side_effect = {20: mgr_role}.get
    guild.get_member.side_effect = {10: opener_member, 11: added_member}.get
    guild.get_channel.side_effect = {
        ticket.channel_id: ticket_channel,
        8001: transcript_channel,
    }.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)

    claim_token = uuid.uuid4()

    async def _transition(_session, tid, **kwargs):
        ticket.status = TicketStatus.CLOSING.value
        ticket.close_claim_token = claim_token
        ticket.overwrites_dirty = True
        ticket.overwrites_version += 1
        return ticket

    async def _revert(_session, tid, token):
        assert token == claim_token
        ticket.status = TicketStatus.OPEN.value
        ticket.close_claim_token = None
        ticket.overwrites_dirty = True
        ticket.overwrites_version += 1
        return ticket

    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.services.tickets.tickets_db.transition_open_to_closing", _transition),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty",
            AsyncMock(return_value=True),
        ),
        patch("shadow_bot.services.tickets.tickets_db.revert_closing_to_open", _revert),
    ):
        res = await service.close_ticket(
            guild, ticket.id, actor_user_id=20, actor_role_ids=[20], reason="done"
        )

    assert res.ok is False
    # Locked read-only BEFORE reading history, then restored via reconciler after rollback.
    assert events == [
        "perm:10:send=False",
        "perm:11:send=False",
        "history",
        "perm:10:send=True",
        "perm:11:send=True",
    ]


@pytest.mark.asyncio
async def test_multipart_transcript_sends_multiple_messages_without_truncation(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery
    # Small filesize limit so 30 messages split into >10 parts (forcing 2+ messages).
    flow.guild.filesize_limit = 1400

    async def history(*, limit, oldest_first):
        for i in range(30):
            yield SimpleNamespace(
                author=SimpleNamespace(display_name="Alice", id=10),
                created_at=flow.ticket.opened_at + timedelta(seconds=i),
                content=f"entry-{i:02d}-" + ("X" * 350),
            )

    sent_calls: list[dict] = []
    all_text_parts: list[str] = []

    async def _send(**kwargs):
        sent_calls.append(kwargs)
        files = kwargs.get("files") or ([kwargs["file"]] if "file" in kwargs else [])
        for f in files:
            all_text_parts.append(f.fp.read().decode("utf-8"))
        idx = len(sent_calls)
        return SimpleNamespace(
            id=9000 + idx, jump_url=f"https://discord.com/channels/100/8001/{9000 + idx}"
        )

    flow.channel.history = history
    flow.transcript.send.side_effect = _send

    stats = await flow.service.run_recovery_tick()
    assert stats["resumed"] == 1
    assert len(all_text_parts) > 10
    assert len(sent_calls) >= 2
    # First message carries the summary embed; subsequent messages carry continuation text.
    assert "embed" in sent_calls[0]
    assert "embed" not in sent_calls[1]
    assert all(len(c.get("files", [c.get("file")])) <= 10 for c in sent_calls)
    # First message's URL is the one stored.
    assert flow.mark_closed.call_args.kwargs["transcript_message_url"] == (
        "https://discord.com/channels/100/8001/9001"
    )
    combined = "\n".join(all_text_parts)
    for i in range(30):
        assert f"entry-{i:02d}-" in combined


@pytest.mark.asyncio
async def test_intent_disabled_close_succeeds_and_rules_show_warns(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery
    flow.service.bot.settings = SimpleNamespace(enable_message_content_intent=False)
    captured_parts: list[str] = []

    async def history(*, limit, oldest_first):
        yield SimpleNamespace(
            author=SimpleNamespace(display_name="Alice", id=10),
            created_at=flow.ticket.opened_at,
            content="",
        )

    async def _send(*, file, **kwargs):
        captured_parts.append(file.fp.read().decode("utf-8"))
        return SimpleNamespace(jump_url=flow.transcript_url)

    flow.channel.history = history
    flow.transcript.send.side_effect = _send

    stats = await flow.service.run_recovery_tick()
    assert stats["resumed"] == 1
    assert "message content unavailable (intent disabled)" in captured_parts[0]

    # /tickets rules show also warns about intent disabled.
    cog = TicketsCog(flow.service.bot)
    cog._require_manage_tickets = AsyncMock(return_value=Authority.GUILD_OWNER)  # type: ignore[method-assign]
    interaction = MagicMock()
    interaction.guild_id = 100
    interaction.guild = flow.guild
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=_make_settings_obj()),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.list_ticket_types", AsyncMock(return_value=[])),
    ):
        await cog.rules_show.callback(cog, interaction, type_key=None)
    embed = interaction.response.send_message.call_args.kwargs["embed"]
    assert any("message-content intent is disabled" in f.value.lower() for f in embed.fields)


@pytest.mark.asyncio
async def test_reconciler_stale_roles_grant_revoke_departed_member_and_readonly() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[21])
    ticket = _make_ticket_obj(channel_id=5010, opener_user_id=10)
    ticket.type_id = ttype.id
    ticket.added_user_ids = [11, 12]  # 12 left the guild!
    ticket.overwrites_dirty = True
    ticket.overwrites_version = 3

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    role_stale = MagicMock(spec=discord.Role, id=20)
    role_current = MagicMock(spec=discord.Role, id=21)
    opener = MagicMock(spec=discord.Member, id=10)
    added_present = MagicMock(spec=discord.Member, id=11)

    ch = MagicMock(spec=discord.TextChannel, id=5010)
    ch.overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            manage_channels=True,
            manage_messages=True,
            manage_permissions=True,
        ),
        role_stale: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }

    applied_calls: list[tuple[object, object]] = []

    async def _set_perms(target, *, overwrite=None, **kwargs):
        # Discord.py 2.7.1 raises ValueError if discord.Object is passed to set_permissions.
        if isinstance(target, discord.Object):
            raise ValueError("Cannot pass discord.Object to set_permissions")
        applied_calls.append((target, overwrite))
        if overwrite is None:
            ch.overwrites.pop(target, None)
        else:
            ch.overwrites[target] = overwrite

    ch.set_permissions = AsyncMock(side_effect=_set_perms)

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_channel.side_effect = {5010: ch}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    guild.get_role.side_effect = {20: role_stale, 21: role_current}.get
    guild.get_member.side_effect = {10: opener, 11: added_present}.get
    fake_404 = MagicMock(status=404, reason="Not Found")
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(fake_404, "Unknown Member"))
    bot.get_guild.return_value = guild

    clear_dirty = AsyncMock(return_value=True)
    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty", clear_dirty),
    ):
        ok = await service.reconcile_ticket_overwrites(ticket.id, guild=guild)

    assert ok.ok is True
    assert ok.applied_version == 3
    assert ok.dirty_cleared is True
    clear_dirty.assert_awaited_once()
    assert clear_dirty.call_args.args[1:] == (ticket.id, 3)
    # Stale role 20 removed, role 21 added, present members writable, departed 12 skipped.
    assert role_stale not in ch.overwrites
    assert role_current in ch.overwrites
    assert ch.overwrites[opener].send_messages is True
    assert ch.overwrites[added_present].send_messages is True
    assert all(not isinstance(t, discord.Object) for t, _ in applied_calls)

    # Latest DB state wins: revoking role 21 removes it even after an earlier grant.
    ttype.manage_role_ids = []
    ticket.status = TicketStatus.CLOSING.value
    ticket.overwrites_version = 4
    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty", clear_dirty),
    ):
        ok2 = await service.reconcile_ticket_overwrites(ticket.id, guild=guild)

    assert ok2.ok is True
    assert ok2.applied_version == 4
    assert ok2.dirty_cleared is True
    assert role_current not in ch.overwrites
    assert ch.overwrites[opener].send_messages is False
    assert ch.overwrites[added_present].send_messages is False


@pytest.mark.asyncio
async def test_validate_transcript_channel_and_rules_set_rejection() -> None:
    from shadow_bot.services.tickets import validate_transcript_channel

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)

    # 1. Ticket channel rejected.
    ch = MagicMock(spec=discord.TextChannel, id=5001)
    err = validate_transcript_channel(guild, ch, is_ticket_channel=True)
    assert err is not None and "ticket channel" in err.lower()

    # 2. @everyone can view -> rejected.
    ch_pub = MagicMock(spec=discord.TextChannel, id=8001)
    ch_pub.permissions_for.side_effect = lambda target: (
        SimpleNamespace(view_channel=True)
        if target is guild.default_role
        else SimpleNamespace(
            view_channel=True, send_messages=True, attach_files=True, embed_links=True
        )
    )
    err_pub = validate_transcript_channel(guild, ch_pub)
    assert err_pub is not None and "@everyone" in err_pub

    # 3. Missing bot permissions -> rejected.
    ch_noperms = MagicMock(spec=discord.TextChannel, id=8002)
    ch_noperms.permissions_for.side_effect = lambda target: (
        SimpleNamespace(view_channel=False)
        if target is guild.default_role
        else SimpleNamespace(
            view_channel=True, send_messages=False, attach_files=False, embed_links=True
        )
    )
    err_perms = validate_transcript_channel(guild, ch_noperms)
    assert err_perms is not None and "Send Messages" in err_perms and "Attach Files" in err_perms

    # 4. Private channel with full bot permissions -> valid.
    ch_ok = MagicMock(spec=discord.TextChannel, id=8003)
    ch_ok.permissions_for.side_effect = lambda target: (
        SimpleNamespace(view_channel=False)
        if target is guild.default_role
        else SimpleNamespace(
            view_channel=True, send_messages=True, attach_files=True, embed_links=True
        )
    )
    assert validate_transcript_channel(guild, ch_ok) is None

    # 5. /tickets rules set refuses public transcript channel before writing to DB.
    bot = _make_fake_bot()
    bot.tickets = TicketService(bot)
    cog = TicketsCog(bot)
    cog._require_manage_tickets = AsyncMock(return_value=Authority.GUILD_OWNER)  # type: ignore[method-assign]
    guild.get_channel.return_value = ch_pub
    interaction = MagicMock()
    interaction.guild = guild
    interaction.guild_id = 100
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=None),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_server_rule", AsyncMock()) as set_rule_m,
    ):
        await cog.rules_set.callback(
            cog,
            interaction,
            rule=discord.app_commands.Choice(
                name="transcript_channel_id", value="transcript_channel_id"
            ),
            value="<#8001>",
            type_key=None,
        )
    set_rule_m.assert_not_awaited()
    assert "@everyone" in interaction.response.send_message.call_args.args[0]


@pytest.mark.asyncio
async def test_permissions_revoke_sync_failure_replies_pending_and_recovery_applies() -> None:
    bot = _make_fake_bot()
    bot.tickets = TicketService(bot)
    cog = PermissionsCog(bot)
    cog._authorise = AsyncMock(return_value=(MagicMock(), Authority.GUILD_OWNER))  # type: ignore[method-assign]

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    owner = MagicMock(spec=discord.Member, id=1)
    role = MagicMock(spec=discord.Role, id=555)
    role.is_default.return_value = False
    role.mention = "<@&555>"

    setup_ch = MagicMock(spec=discord.TextChannel, id=8001)
    setup_ch.overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            attach_files=True,
            read_message_history=True,
        ),
        owner: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
        role: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
    }

    fake_503 = MagicMock(status=503, reason="Service Unavailable")
    setup_ch.set_permissions = AsyncMock(side_effect=discord.HTTPException(fake_503, "busy"))

    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_channel.side_effect = {8001: setup_ch}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    guild.get_role.side_effect = {555: role}.get
    guild.get_member.side_effect = {1: owner}.get
    bot.get_guild.return_value = guild

    interaction = MagicMock()
    interaction.guild = guild
    interaction.guild_id = 100
    interaction.user = SimpleNamespace(id=1)
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    settings = _make_settings_obj(transcript_channel_id=8001)
    settings.setup_transcript_channel_id = 8001
    choice = discord.app_commands.Choice(name="Manage tickets", value="manage_tickets")

    async def _mark_dirty(_session, gid):
        settings.transcript_overwrites_dirty = True
        settings.transcript_overwrites_version += 1
        return True

    async def _clear_dirty(_session, gid, version):
        if settings.transcript_overwrites_version == version:
            settings.transcript_overwrites_dirty = False
            return True
        return False

    with (
        patch(
            "shadow_bot.cogs.permissions.permissions_db.revoke_capability",
            AsyncMock(return_value=True),
        ),
        patch(
            "shadow_bot.cogs.permissions.tickets_db.mark_transcript_overwrites_dirty", _mark_dirty
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch(
            "shadow_bot.services.tickets.permissions_db.list_grants",
            AsyncMock(return_value=[]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_transcript_overwrites_dirty",
            _clear_dirty,
        ),
    ):
        await cog.revoke.callback(cog, interaction, role=role, capability=choice)

    reply_text = interaction.response.send_message.call_args.args[0]
    assert "Discord channel sync pending; will retry automatically" in reply_text
    assert settings.transcript_overwrites_dirty is True

    # Next recovery tick succeeds and removes the revoked role's overwrite.
    async def _apply_ok(target, *, overwrite=None, **kwargs):
        if overwrite is None:
            setup_ch.overwrites.pop(target, None)
        else:
            setup_ch.overwrites[target] = overwrite

    setup_ch.set_permissions = AsyncMock(side_effect=_apply_ok)
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_dirty_transcript_settings",
            AsyncMock(return_value=[settings]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(return_value=[]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch(
            "shadow_bot.services.tickets.permissions_db.list_grants",
            AsyncMock(return_value=[]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_transcript_overwrites_dirty",
            _clear_dirty,
        ),
    ):
        stats = await bot.tickets.run_recovery_tick()

    assert stats["transcript_reconciled"] == 1
    assert settings.transcript_overwrites_dirty is False
    assert role not in setup_ch.overwrites


@pytest.mark.asyncio
async def test_logging_cog_skips_message_events_for_ticket_channels() -> None:
    from shadow_bot.cogs.logging_cog import LoggingCog

    bot = _make_fake_bot()
    bot.settings = SimpleNamespace(enable_message_content_intent=True)
    tickets_svc = TicketService(bot)
    tickets_svc._known_ticket_channel_ids.add(5001)
    bot.tickets = tickets_svc

    guild = MagicMock(spec=discord.Guild, id=100)
    bot.get_guild.return_value = guild

    log_service = MagicMock()
    log_service.record_server_event = AsyncMock()
    bot.audit_log = log_service
    cog = LoggingCog(bot)
    cog.service = log_service

    edit_payload = SimpleNamespace(
        guild_id=100, channel_id=5001, message_id=1, cached_message=None, data={}
    )
    del_payload = SimpleNamespace(guild_id=100, channel_id=5001, message_id=1, cached_message=None)
    bulk_payload = SimpleNamespace(
        guild_id=100, channel_id=5001, message_ids={1, 2}, cached_messages=[]
    )

    await cog.on_raw_message_edit(edit_payload)  # type: ignore[arg-type]
    await cog.on_raw_message_delete(del_payload)  # type: ignore[arg-type]
    await cog.on_raw_bulk_message_delete(bulk_payload)  # type: ignore[arg-type]

    log_service.record_server_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_activity_throttle_buffers_latest_and_flushes_before_inactivity() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot, activity_throttle_seconds=60.0)
    service._open_channel_ids.add(5001)

    t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=20)
    t2 = t0 + timedelta(seconds=45)

    touch_mock = AsyncMock(return_value=True)
    with patch("shadow_bot.services.tickets.tickets_db.touch_ticket_activity", touch_mock):
        assert await service.record_activity(5001, now_mono=100.0, now_utc=t0) is True
        # Throttled calls buffer the latest timestamp rather than dropping it.
        assert await service.record_activity(5001, now_mono=120.0, now_utc=t1) is False
        assert await service.record_activity(5001, now_mono=145.0, now_utc=t2) is False
        assert service._pending_activity[5001] == t2

        # Flush writes the latest buffered timestamp (t2).
        flushed = await service.flush_pending_activity()
        assert flushed == 1
        assert 5001 not in service._pending_activity
        assert touch_mock.await_count == 2
        assert touch_mock.call_args_list[1].kwargs["now_utc"] == t2


@pytest.mark.asyncio
async def test_add_member_refused_while_closing_and_enforces_cap_and_uses_reconciler() -> None:
    from shadow_bot.domain.tickets import TicketMemberLimitError

    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(opener_user_id=10)
    ttype = _make_type_obj(ticket.type_id, manage_role_ids=[20])
    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    channel = MagicMock(spec=discord.TextChannel, id=ticket.channel_id)
    channel.overwrites = {}
    actor = SimpleNamespace(id=20, roles=[SimpleNamespace(id=20)])
    target = SimpleNamespace(id=30, bot=False, mention="<@30>")

    # 1. Refused when ticket is closing.
    closing_ticket = _make_ticket_obj(opener_user_id=10, status=TicketStatus.CLOSING.value)
    with patch(
        "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
        AsyncMock(return_value=closing_ticket),
    ):
        closing_res = await service.add_member(guild, channel, actor=actor, target=target)  # type: ignore[arg-type]
    assert closing_res.ok is False
    assert "not an open ticket" in closing_res.message.lower()

    # 2. Also refused if status transitions to closing before FOR UPDATE lock is acquired.
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.add_ticket_member",
            AsyncMock(return_value=(None, False)),
        ),
    ):
        race_res = await service.add_member(guild, channel, actor=actor, target=target)  # type: ignore[arg-type]
    assert race_res.ok is False
    assert "not an open ticket" in race_res.message.lower()

    # 3. On Discord reconcile failure, DB stays dirty (no compensation rollback) & replies pending.
    fake_resp = MagicMock(status=403, reason="Forbidden")
    channel.set_permissions = AsyncMock(side_effect=discord.HTTPException(fake_resp, "denied"))
    guild.get_channel.side_effect = {ticket.channel_id: channel}.get
    guild.get_role.return_value = MagicMock(spec=discord.Role, id=20)
    guild.get_member.side_effect = {10: MagicMock(spec=discord.Member, id=10), 30: target}.get
    add_m = AsyncMock(return_value=(ticket, True))
    audit_m = AsyncMock()
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=ticket),
        ),
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.add_ticket_member", add_m),
        patch("shadow_bot.services.tickets.logging_db.record_bot_audit_event", audit_m),
    ):
        res = await service.add_member(guild, channel, actor=actor, target=target)  # type: ignore[arg-type]
    assert res.ok is True
    assert "sync pending" in res.message.lower()
    add_m.assert_awaited_once()
    audit_m.assert_awaited_once()

    # 4. Cap enforcement returns a clean failure message without touching Discord.
    channel.set_permissions = AsyncMock()
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_by_channel",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.add_ticket_member",
            AsyncMock(
                side_effect=TicketMemberLimitError("A ticket can have at most 10 added members.")
            ),
        ),
    ):
        cap_res = await service.add_member(guild, channel, actor=actor, target=target)  # type: ignore[arg-type]
    assert cap_res.ok is False
    assert "10" in cap_res.message
    channel.set_permissions.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_ticket_timeout_cleans_up_late_channel() -> None:
    import asyncio

    bot = _make_fake_bot()
    service = TicketService(bot, channel_create_timeout_seconds=0.02)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[20])
    settings = _make_settings_obj()
    late_channel = MagicMock(spec=discord.TextChannel, id=9999)
    late_channel.delete = AsyncMock()

    async def _slow_create(**kwargs):
        await asyncio.sleep(0.05)
        return late_channel

    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.me.guild_permissions = SimpleNamespace(
        manage_channels=True, manage_roles=True, attach_files=True
    )
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.get_role.return_value = MagicMock(spec=discord.Role, id=20)
    guild.get_member.return_value = MagicMock(spec=discord.Member, id=10)
    guild.create_text_channel = _slow_create
    member = SimpleNamespace(id=10, roles=[])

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
    ):
        res = await service.open_ticket(guild, member, ttype.id)  # type: ignore[arg-type]
        assert res.ok is False
        assert "timed out" in res.message.lower()
        # Allow the late create_text_channel task and its cleanup callback to finish.
        await asyncio.sleep(0.08)

    late_channel.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_discord_limits_panel_budget_pagination_category_cap_and_role_warning() -> None:
    from shadow_bot.cogs.tickets import TicketOpenSelect, TicketPanelView
    from shadow_bot.domain.tickets import format_panel_description
    from shadow_bot.services.tickets import unmentionable_manage_roles

    # 1. Panel description stays <= 4096 even with 40 long-description types.
    long_entries = [(None, f"Support Type {i}", "D" * 180) for i in range(40)]
    desc = format_panel_description(long_entries)
    assert len(desc) <= 4096

    # 2. >25 types paginate into multiple TicketOpenSelect items covering all types.
    types_30 = [_make_type_obj(uuid.uuid4()) for _ in range(30)]
    for i, t in enumerate(types_30):
        t.label = f"Type {i + 1}"
    view = TicketPanelView(100, types_30)
    selects = [item for item in view.children if isinstance(item, TicketOpenSelect)]
    assert len(selects) == 2
    all_values = [opt.value for sel in selects for opt in sel.item.options]
    assert len(all_values) == 30
    assert len(set(all_values)) == 30

    # 3. Category 50-channel limit gives clear error.
    bot = _make_fake_bot()
    service = TicketService(bot)
    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[20])
    ttype.parent_category_id = 7000
    full_cat = MagicMock(spec=discord.CategoryChannel, id=7000)
    full_cat.name = "Tickets"
    full_cat.channels = [object() for _ in range(50)]
    full_cat.permissions_for.return_value = SimpleNamespace(
        manage_channels=True, manage_roles=True, attach_files=True
    )
    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.get_channel.side_effect = {7000: full_cat}.get
    member = SimpleNamespace(id=10, roles=[])
    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=_make_settings_obj()),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.count_open_tickets_for_user",
            AsyncMock(return_value=0),
        ),
    ):
        res = await service.open_ticket(guild, member, ttype.id)  # type: ignore[arg-type]
    assert res.ok is False
    assert "50-channel limit" in res.message

    # 4. Non-mentionable manage role warning.
    role_unm = SimpleNamespace(id=20, mentionable=False, mention="<@&20>")
    guild.get_role.side_effect = {20: role_unm}.get
    guild.me.guild_permissions = SimpleNamespace(mention_everyone=False)
    assert unmentionable_manage_roles(guild, [20]) == [role_unm]
    guild.me.guild_permissions = SimpleNamespace(mention_everyone=True)
    assert unmentionable_manage_roles(guild, [20]) == []


@pytest.mark.asyncio
async def test_persistent_controls_strict_uuid_and_channel_guild_binding() -> None:
    import re

    from shadow_bot.cogs.tickets import TicketCloseButton, TicketOpenButton, TicketOpenSelect

    # Strict UUID regex rejects non-UUID 36-char strings.
    open_re = re.compile(TicketOpenButton.__discord_ui_compiled_template__.pattern)
    close_re = re.compile(TicketCloseButton.__discord_ui_compiled_template__.pattern)
    valid_uuid = str(uuid.uuid4())
    assert open_re.match(f"ticket:open:{valid_uuid}") is not None
    assert open_re.match("ticket:open:" + ("-" * 36)) is None
    assert close_re.match(f"ticket:close:{valid_uuid}") is not None
    assert close_re.match("ticket:close:" + ("a" * 36)) is None

    # Close button rejects press outside its ticket channel.
    bot = _make_fake_bot()
    cog = TicketsCog(bot)
    ticket = _make_ticket_obj(channel_id=5001)
    interaction = MagicMock()
    interaction.guild = SimpleNamespace(id=100, owner_id=1)
    interaction.channel_id = 9999  # Different channel!
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    with patch("shadow_bot.cogs.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)):
        await cog.handle_close_button(interaction, ticket.id)
    interaction.response.send_message.assert_awaited_once()
    assert (
        "inside its ticket channel" in interaction.response.send_message.call_args.args[0].lower()
    )

    # Select callback rejects guild_id mismatch.
    sel = TicketOpenSelect(guild_id=100)
    sel_interaction = MagicMock()
    sel_interaction.guild_id = 200  # Different guild!
    sel_interaction.response = MagicMock()
    sel_interaction.response.send_message = AsyncMock()
    await sel.callback(sel_interaction)
    sel_interaction.response.send_message.assert_awaited_once()
    assert "different server" in sel_interaction.response.send_message.call_args.args[0].lower()


# --- Fix round 2 tests (Designs A & B + multi-message panel) -----------------


@pytest.mark.asyncio
async def test_lost_lease_mid_upload_stops_without_further_sends_audit_delete_or_rollback(
    closing_ticket_recovery,
    monkeypatch,
) -> None:
    flow = closing_ticket_recovery
    # Force 2 batches (>10 parts) so we can lose the lease between batch 1 and batch 2.
    flow.guild.filesize_limit = 1400

    async def history(*, limit, oldest_first):
        for i in range(30):
            yield SimpleNamespace(
                author=SimpleNamespace(display_name="Alice", id=10),
                created_at=flow.ticket.opened_at + timedelta(seconds=i),
                content=f"msg-{i:02d}-" + ("A" * 350),
            )

    send_count = 0

    async def _send(**kwargs):
        nonlocal send_count
        send_count += 1
        # Simulate another worker stealing the lease right after batch 1 is sent.
        if send_count == 1:
            flow.ticket.close_claim_token = uuid.uuid4()
        return SimpleNamespace(
            id=9100 + send_count,
            jump_url=f"https://discord.com/channels/100/8001/{9100 + send_count}",
        )

    revert_mock = AsyncMock()
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.revert_closing_to_open", revert_mock
    )
    flow.channel.history = history
    flow.transcript.send.side_effect = _send

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 0
    assert send_count == 1  # Stopped immediately; batch 2 was never sent.
    flow.audit.assert_not_awaited()
    flow.channel.delete.assert_not_awaited()
    flow.mark_closed.assert_not_awaited()
    revert_mock.assert_not_awaited()  # Never rolls back a ticket it no longer owns.


@pytest.mark.asyncio
async def test_recovery_uses_fresh_claimed_row_not_stale_snapshot(monkeypatch) -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    # Stale snapshot read before claiming shows transcript_complete=False.
    stale_ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value)
    stale_ticket.transcript_complete = False
    stale_ticket.transcript_message_url = None

    # Fresh row returned by claim_closing_ticket shows transcript was already completed!
    fresh_token = uuid.uuid4()
    fresh_ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value)
    fresh_ticket.id = stale_ticket.id
    fresh_ticket.type_id = stale_ticket.type_id
    fresh_ticket.channel_id = stale_ticket.channel_id
    fresh_ticket.close_claim_token = fresh_token
    fresh_ticket.close_claimed_until = datetime.now(UTC) + timedelta(seconds=120)
    fresh_ticket.transcript_complete = True
    fresh_ticket.transcript_message_url = "https://discord.com/channels/100/8001/9999"

    ttype = _make_type_obj(stale_ticket.type_id)
    settings = _make_settings_obj(transcript_channel_id=8001)

    channel = MagicMock(spec=discord.TextChannel, id=stale_ticket.channel_id)
    channel.delete = AsyncMock()
    transcript_ch = MagicMock(spec=discord.TextChannel, id=8001)
    transcript_ch.send = AsyncMock()

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.name = "Test"
    guild.get_channel.side_effect = {stale_ticket.channel_id: channel, 8001: transcript_ch}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    bot.get_guild.return_value = guild

    audit_m = AsyncMock(return_value=True)
    closed_m = AsyncMock(return_value=fresh_ticket)

    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.list_dirty_transcript_settings",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
        AsyncMock(return_value=[(stale_ticket, ttype, settings)]),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.claim_closing_ticket",
        AsyncMock(return_value=fresh_ticket),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
        AsyncMock(return_value=fresh_ticket),
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.record_close_audit_once",
        audit_m,
    )
    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.mark_ticket_closed",
        closed_m,
    )

    stats = await service.run_recovery_tick()

    assert stats["resumed"] == 1
    # Used fresh_ticket (transcript_complete=True), so no re-upload occurred!
    transcript_ch.send.assert_not_awaited()
    channel.delete.assert_awaited_once()
    closed_m.assert_awaited_once()
    assert (
        closed_m.call_args.kwargs["transcript_message_url"] == fresh_ticket.transcript_message_url
    )


@pytest.mark.asyncio
async def test_partial_upload_resume_deletes_old_partial_messages_and_reposts_cleanly(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery
    # Simulate a previous worker that crashed after sending 2 partial messages.
    flow.ticket.transcript_message_ids = [7001, 7002]
    flow.ticket.transcript_complete = False

    deleted_partial_ids: list[int] = []

    def _get_partial(mid: int):
        async def _del():
            deleted_partial_ids.append(mid)

        return SimpleNamespace(delete=_del)

    flow.transcript.get_partial_message = _get_partial

    async def history(*, limit, oldest_first):
        yield SimpleNamespace(
            author=SimpleNamespace(display_name="Alice", id=10),
            created_at=flow.ticket.opened_at,
            content="hello world",
        )

    flow.channel.history = history

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 1
    assert deleted_partial_ids == [7001, 7002]
    flow.clear_msgs.assert_awaited_once_with(flow.ticket.id)
    flow.transcript.send.assert_awaited_once()
    assert flow.ticket.transcript_complete is True
    assert flow.ticket.transcript_message_ids == [9001]


@pytest.mark.asyncio
async def test_audit_written_once_across_crash_and_retry_with_transcripts_disabled(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery
    flow.settings.transcripts_enabled = False

    resp = MagicMock(status=503, reason="Service Unavailable")
    flow.channel.delete.side_effect = [discord.HTTPException(resp, "retry"), None]

    # Tick 1: writes audit once, fails channel delete, releases claim.
    stats1 = await flow.service.run_recovery_tick()
    assert stats1["resumed"] == 0
    flow.audit.assert_awaited_once()
    assert flow.ticket.close_audited_at is not None

    # Tick 2: audit already persisted -> skipped; channel deleted and finalized.
    stats2 = await flow.service.run_recovery_tick()
    assert stats2["resumed"] == 1
    flow.audit.assert_awaited_once()  # Still strictly once!
    flow.transcript.send.assert_not_awaited()
    assert flow.channel.delete.await_count == 2
    flow.mark_closed.assert_awaited_once()


async def test_recovery_keeps_transcript_required_when_rule_disabled_mid_close(
    closing_ticket_recovery,
) -> None:
    """A close that began with transcripts on must not delete the channel untranscribed."""
    flow = closing_ticket_recovery
    flow.ticket.transcript_required = True
    flow.settings.transcripts_enabled = False  # staff turned transcripts off meanwhile
    effects: list[str] = []

    async def history(*, limit, oldest_first):
        yield SimpleNamespace(
            author=SimpleNamespace(display_name="Member", id=10),
            created_at=flow.ticket.opened_at,
            content="hello",
        )

    async def upload(*, file, **kwargs):
        effects.append("upload")
        return SimpleNamespace(jump_url=flow.transcript_url)

    flow.channel.history = history
    flow.transcript.send.side_effect = upload
    flow.channel.delete.side_effect = lambda **kwargs: effects.append("delete")

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 1
    assert effects == ["upload", "delete"]


async def test_close_rolls_back_when_history_page_fetch_stalls(
    closing_ticket_recovery, monkeypatch
) -> None:
    flow = closing_ticket_recovery
    monkeypatch.setattr("shadow_bot.services.tickets.HISTORY_FETCH_TIMEOUT_SECONDS", 0.05)
    revert = AsyncMock(return_value=None)
    monkeypatch.setattr("shadow_bot.services.tickets.tickets_db.revert_closing_to_open", revert)

    async def stalled_history(*, limit, oldest_first):
        await asyncio.sleep(5)
        yield None  # pragma: no cover

    flow.channel.history = stalled_history

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 0
    revert.assert_awaited_once()
    flow.channel.delete.assert_not_awaited()
    flow.transcript.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_preserves_persisted_close_kind_for_auto_close(
    closing_ticket_recovery,
) -> None:
    flow = closing_ticket_recovery
    flow.ticket.close_kind = "auto_inactive"
    flow.ticket.closed_by_user_id = None
    flow.ticket.close_reason = "Auto-closed after 24h of inactivity"

    async def history(*, limit, oldest_first):
        if False:
            yield None

    flow.channel.history = history

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 1
    flow.audit.assert_awaited_once()
    assert flow.audit.call_args.kwargs["event_type"] == "ticket_auto_closed"


@pytest.mark.asyncio
async def test_close_aborts_and_rolls_back_when_readonly_reconcile_fails() -> None:
    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(opener_user_id=10)
    ttype = _make_type_obj(ticket.type_id, manage_role_ids=[20])
    settings = _make_settings_obj(transcript_channel_id=8001)

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    mgr_role = MagicMock(spec=discord.Role, id=20)
    opener = MagicMock(spec=discord.Member, id=10)

    ticket_channel = MagicMock(spec=discord.TextChannel, id=ticket.channel_id)
    ticket_channel.overwrites = {}
    fake_403 = MagicMock(status=403, reason="Forbidden")
    ticket_channel.set_permissions = AsyncMock(side_effect=discord.HTTPException(fake_403, "nope"))
    history_called = False

    async def _history(**kwargs):
        nonlocal history_called
        history_called = True
        if False:
            yield None

    ticket_channel.history = _history
    ticket_channel.delete = AsyncMock()

    transcript_channel = MagicMock(spec=discord.TextChannel, id=8001)
    transcript_channel.send = AsyncMock()

    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.name = "Test"
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_role.side_effect = {20: mgr_role}.get
    guild.get_member.side_effect = {10: opener}.get
    guild.get_channel.side_effect = {
        ticket.channel_id: ticket_channel,
        8001: transcript_channel,
    }.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)

    claim_token = uuid.uuid4()

    async def _transition(_session, tid, **kwargs):
        ticket.status = TicketStatus.CLOSING.value
        ticket.close_claim_token = claim_token
        return ticket

    revert_mock = AsyncMock(return_value=ticket)

    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.services.tickets.tickets_db.transition_open_to_closing", _transition),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch("shadow_bot.services.tickets.tickets_db.revert_closing_to_open", revert_mock),
    ):
        res = await service.close_ticket(
            guild, ticket.id, actor_user_id=20, actor_role_ids=[20], reason="done"
        )

    assert res.ok is False
    assert "read-only" in res.message.lower()
    assert history_called is False  # Never read history when read-only reconcile failed!
    transcript_channel.send.assert_not_awaited()
    ticket_channel.delete.assert_not_awaited()
    revert_mock.assert_awaited_once()
    assert revert_mock.call_args.args[2] == claim_token


@pytest.mark.asyncio
async def test_panel_republish_edits_in_place_and_deletes_leftover_continuations() -> None:
    bot = _make_fake_bot()
    cog = TicketsCog(bot)
    cog._require_manage_tickets = AsyncMock(return_value=Authority.GUILD_OWNER)  # type: ignore[method-assign]

    # Build 130 types (> 125 per message) for a 2-message panel, then shrink to 3 types (1 message).
    types_many = [_make_type_obj(uuid.uuid4()) for _ in range(130)]
    for i, t in enumerate(types_many):
        t.label = f"Type {i + 1}"

    msg_1001 = MagicMock(id=1001)
    msg_1001.edit = AsyncMock(return_value=msg_1001)
    msg_1001.delete = AsyncMock()
    msg_1002 = MagicMock(id=1002)
    msg_1002.edit = AsyncMock(return_value=msg_1002)
    msg_1002.delete = AsyncMock()

    channel = MagicMock(spec=discord.TextChannel, id=5555)
    channel.mention = "<#5555>"
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True
    )
    channel.fetch_message = AsyncMock(side_effect=lambda mid: {1001: msg_1001, 1002: msg_1002}[mid])
    channel.send = AsyncMock(side_effect=[msg_1001, msg_1002])

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)

    interaction = MagicMock()
    interaction.guild = guild
    interaction.guild_id = 100
    interaction.user = SimpleNamespace(id=1)
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    settings = _make_settings_obj()
    saved_ids: list[list[int]] = []

    async def _set_panel(_session, gid, cid, mids):
        settings.panel_channel_id = cid
        settings.panel_message_ids = list(mids)
        saved_ids.append(list(mids))
        return settings

    # 1. Initial publish of 130 types -> posts 2 messages [1001, 1002].
    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.list_ticket_types",
            AsyncMock(return_value=types_many),
        ),
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_panel_location", _set_panel),
        patch("shadow_bot.cogs.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.tickets_panel.callback(cog, interaction, channel)

    assert saved_ids[-1] == [1001, 1002]
    assert channel.send.await_count == 2

    # 2. Republish with 130 types -> edits both 1001 and 1002 in place (no new sends).
    channel.send.reset_mock()
    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.list_ticket_types",
            AsyncMock(return_value=types_many),
        ),
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_panel_location", _set_panel),
        patch("shadow_bot.cogs.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.tickets_panel.callback(cog, interaction, channel)

    assert saved_ids[-1] == [1001, 1002]
    channel.send.assert_not_awaited()
    msg_1001.edit.assert_awaited_once()
    msg_1002.edit.assert_awaited_once()

    # 3. Republish with 3 types -> edits 1001 in place and deletes leftover continuation 1002!
    msg_1001.edit.reset_mock()
    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.list_ticket_types",
            AsyncMock(return_value=types_many[:3]),
        ),
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_panel_location", _set_panel),
        patch("shadow_bot.cogs.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.tickets_panel.callback(cog, interaction, channel)

    assert saved_ids[-1] == [1001]
    msg_1001.edit.assert_awaited_once()
    msg_1002.delete.assert_awaited_once()


# --- Round 3 targeted fix tests (P1-1, P1-2, P2, P3) -------------------------


@pytest.mark.asyncio
async def test_concurrent_reconciles_serialize_and_preserve_closing_readonly() -> None:
    """Two overlapping reconciles with a version bump between them serialize per channel;
    final Discord state matches the latest DB state (closing stays read-only).
    """
    import asyncio

    bot = _make_fake_bot()
    service = TicketService(bot)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[20])
    ticket = _make_ticket_obj(channel_id=5090, opener_user_id=10)
    ticket.type_id = ttype.id
    ticket.overwrites_version = 1
    ticket.overwrites_dirty = True

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    mgr_role = MagicMock(spec=discord.Role, id=20)
    opener = MagicMock(spec=discord.Member, id=10)

    # Live Discord overwrites state shared across fresh fetches.
    live_overwrites: dict = {
        everyone: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            manage_channels=True,
            manage_messages=True,
            manage_permissions=True,
        ),
        mgr_role: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            manage_messages=True,
        ),
    }

    first_write_entered = asyncio.Event()
    release_first_write = asyncio.Event()
    write_count = 0

    async def _set_perms(target, *, overwrite=None, reason=None):
        nonlocal write_count
        write_count += 1
        if write_count == 1:
            first_write_entered.set()
            await release_first_write.wait()
        if overwrite is None:
            live_overwrites.pop(target, None)
        else:
            live_overwrites[target] = overwrite

    def _make_fresh_channel():
        ch = MagicMock(spec=discord.TextChannel, id=5090)
        ch.overwrites = dict(live_overwrites)
        ch.set_permissions = AsyncMock(side_effect=_set_perms)
        return ch

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_role.side_effect = {20: mgr_role}.get
    guild.get_member.side_effect = {10: opener}.get
    guild.fetch_channel = AsyncMock(side_effect=lambda cid: _make_fresh_channel())
    bot.get_guild.return_value = guild

    async def _clear_dirty(_session, tid, expected_version):
        if ticket.overwrites_version == expected_version:
            ticket.overwrites_dirty = False
            return True
        return False

    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty", _clear_dirty),
    ):
        # Start reconcile #1 (open state, v1).
        t1 = asyncio.create_task(service.reconcile_ticket_overwrites(ticket.id, guild=guild))
        await first_write_entered.wait()

        # While reconcile #1 is mid-apply, ticket transitions to closing (v2) and #2 starts.
        ticket.status = TicketStatus.CLOSING.value
        ticket.overwrites_version = 2
        ticket.overwrites_dirty = True
        t2 = asyncio.create_task(service.reconcile_ticket_overwrites(ticket.id, guild=guild))
        await asyncio.sleep(0)

        # Unblock reconcile #1: its v1 clear_dirty fails, so it retries at v2 inside the lock,
        # and reconcile #2 runs after it cleanly.
        release_first_write.set()
        res1, res2 = await asyncio.gather(t1, t2)

    assert res1.ok is True and res1.applied_version == 2 and res1.dirty_cleared is True
    assert res2.ok is True and res2.applied_version == 2 and res2.dirty_cleared is True
    assert ticket.overwrites_dirty is False
    # Final Discord state MUST be read-only (opener cannot send messages).
    assert live_overwrites[opener].send_messages is False


@pytest.mark.asyncio
async def test_reconcile_uses_fresh_channel_snapshot_not_cache() -> None:
    """Reconcilers must use guild.fetch_channel (fresh snapshot), never cached guild.get_channel."""
    bot = _make_fake_bot()
    service = TicketService(bot)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[])
    ticket = _make_ticket_obj(channel_id=5091, opener_user_id=10)
    ticket.type_id = ttype.id
    ticket.overwrites_version = 2

    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    opener = MagicMock(spec=discord.Member, id=10)
    stale_role = MagicMock(spec=discord.Role, id=77)

    # Cached channel is stale and does NOT show stale_role.
    cached_ch = MagicMock(spec=discord.TextChannel, id=5091)
    cached_ch.overwrites = {}
    cached_ch.set_permissions = AsyncMock()

    # Fresh fetched channel HAS stale_role which must be removed.
    fresh_ch = MagicMock(spec=discord.TextChannel, id=5091)
    fresh_ch.overwrites = {
        stale_role: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }
    removed_targets: list = []

    async def _set_perms(target, *, overwrite=None, reason=None):
        if overwrite is None:
            removed_targets.append(target)

    fresh_ch.set_permissions = AsyncMock(side_effect=_set_perms)

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_channel.return_value = cached_ch
    guild.fetch_channel = AsyncMock(return_value=fresh_ch)
    guild.get_member.side_effect = {10: opener}.get
    guild.get_role.side_effect = {77: stale_role}.get
    bot.get_guild.return_value = guild

    with (
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty",
            AsyncMock(return_value=True),
        ),
    ):
        res = await service.reconcile_ticket_overwrites(ticket.id, guild=guild)

    assert res.ok is True
    guild.fetch_channel.assert_awaited_once_with(5091)
    cached_ch.set_permissions.assert_not_awaited()
    assert stale_role in removed_targets


@pytest.mark.asyncio
async def test_close_refuses_history_when_reconcile_version_is_behind() -> None:
    """Close must refuse to read history and roll back if reconciled version < closing version."""
    from shadow_bot.services.tickets import ReconcileResult

    bot = _make_fake_bot()
    service = TicketService(bot)

    ticket = _make_ticket_obj(status=TicketStatus.OPEN.value)
    ticket.overwrites_version = 4
    ttype = _make_type_obj(ticket.type_id, manage_role_ids=[20])
    settings = _make_settings_obj(transcript_channel_id=8001)

    channel = MagicMock(spec=discord.TextChannel, id=ticket.channel_id)
    history_called = False

    async def _history(**kwargs):
        nonlocal history_called
        history_called = True
        if False:
            yield None

    channel.history = _history
    channel.delete = AsyncMock()
    transcript_ch = MagicMock(spec=discord.TextChannel, id=8001)
    transcript_ch.send = AsyncMock()

    guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
    guild.name = "Test"
    guild.default_role = MagicMock(spec=discord.Role, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    guild.get_channel.side_effect = {ticket.channel_id: channel, 8001: transcript_ch}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)

    claim_token = uuid.uuid4()

    async def _transition(_session, tid, **kwargs):
        ticket.status = TicketStatus.CLOSING.value
        ticket.close_claim_token = claim_token
        ticket.overwrites_version = 5
        ticket.overwrites_dirty = True
        return ticket

    revert_m = AsyncMock(return_value=ticket)
    # Reconcile returns version 4 (< closing_version 5)!
    reconcile_m = AsyncMock(
        return_value=ReconcileResult(ok=True, applied_version=4, dirty_cleared=True)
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
        patch("shadow_bot.services.tickets.tickets_db.transition_open_to_closing", _transition),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch("shadow_bot.services.tickets.tickets_db.revert_closing_to_open", revert_m),
        patch.object(service, "reconcile_ticket_overwrites", reconcile_m),
    ):
        res = await service.close_ticket(
            guild, ticket.id, actor_user_id=20, actor_role_ids=[20], reason="done"
        )

    assert res.ok is False
    assert history_called is False
    transcript_ch.send.assert_not_awaited()
    channel.delete.assert_not_awaited()
    revert_m.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_reconciles_dirty_closing_ticket_even_on_delete_403() -> None:
    """P1-2: a dirty closing ticket with transcript+audit done and 403 on delete still gets
    its overwrites reconciled during recovery so a revoked role loses access immediately.
    """
    bot = _make_fake_bot()
    service = TicketService(bot)

    revoked_role = MagicMock(spec=discord.Role, id=20)
    everyone = MagicMock(spec=discord.Role, id=100)
    bot_member = MagicMock(spec=discord.Member, id=999)
    opener = MagicMock(spec=discord.Member, id=10)

    ttype = _make_type_obj(uuid.uuid4(), manage_role_ids=[])  # Role 20 was revoked!
    ticket = _make_ticket_obj(status=TicketStatus.CLOSING.value, channel_id=5092, opener_user_id=10)
    ticket.type_id = ttype.id
    ticket.transcript_complete = True
    ticket.transcript_message_url = "https://discord.com/channels/100/8001/9001"
    ticket.close_audited_at = datetime.now(UTC)
    ticket.overwrites_dirty = True
    ticket.overwrites_version = 7
    settings = _make_settings_obj(transcript_channel_id=8001)

    channel = MagicMock(spec=discord.TextChannel, id=5092)
    channel.overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            manage_channels=True,
            manage_messages=True,
            manage_permissions=True,
        ),
        opener: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=False,
            read_message_history=True,
            attach_files=False,
        ),
        revoked_role: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }

    async def _set_perms(target, *, overwrite=None, reason=None):
        if overwrite is None:
            channel.overwrites.pop(target, None)
        else:
            channel.overwrites[target] = overwrite

    channel.set_permissions = AsyncMock(side_effect=_set_perms)
    fake_403 = MagicMock(status=403, reason="Forbidden")
    channel.delete = AsyncMock(side_effect=discord.Forbidden(fake_403, "Missing Permissions"))

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.name = "Test"
    guild.default_role = everyone
    guild.me = bot_member
    guild.get_role.side_effect = {20: revoked_role}.get
    guild.get_member.side_effect = {10: opener}.get
    guild.get_channel.side_effect = {5092: channel}.get
    guild.fetch_channel = AsyncMock(side_effect=guild.get_channel.side_effect)
    bot.get_guild.return_value = guild

    claim_token = uuid.uuid4()

    async def _claim(_session, tid, *, lease_seconds=120):
        ticket.close_claim_token = claim_token
        ticket.close_claimed_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        return ticket

    async def _clear_dirty(_session, tid, ver):
        if ver == ticket.overwrites_version:
            ticket.overwrites_dirty = False
            return True
        return False

    with (
        patch(
            "shadow_bot.services.tickets.tickets_db.list_dirty_transcript_settings",
            AsyncMock(return_value=[]),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.list_active_tickets_with_types",
            AsyncMock(return_value=[(ticket, ttype, settings)]),
        ),
        patch("shadow_bot.services.tickets.tickets_db.get_ticket", AsyncMock(return_value=ticket)),
        patch(
            "shadow_bot.services.tickets.tickets_db.get_ticket_type", AsyncMock(return_value=ttype)
        ),
        patch("shadow_bot.services.tickets.tickets_db.clear_ticket_overwrites_dirty", _clear_dirty),
        patch("shadow_bot.services.tickets.tickets_db.claim_closing_ticket", _claim),
        patch(
            "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
            AsyncMock(return_value=ticket),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.record_close_audit_once",
            AsyncMock(return_value=False),
        ),
        patch(
            "shadow_bot.services.tickets.tickets_db.release_closing_ticket_claim",
            AsyncMock(return_value=True),
        ),
    ):
        stats = await service.run_recovery_tick()

    assert stats["reconciled"] == 1
    assert stats["resumed"] == 0  # Delete failed with 403, so ticket remains closing
    assert revoked_role not in channel.overwrites
    assert ticket.overwrites_dirty is False
    channel.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_transcript_cleanup_failure_keeps_ids_uses_saved_channel_and_skips_repost(
    closing_ticket_recovery,
) -> None:
    """P2: cleanup uses transcript_channel_id_used, removes only deleted/NotFound IDs,
    and on any delete failure does NOT repost, keeps ticket closing, and releases the lease.
    """
    flow = closing_ticket_recovery
    # Simulate admin changed transcript_channel_id to 8001, while partial messages were in 8099.
    old_transcript_ch = MagicMock(spec=discord.TextChannel, id=8099)
    fake_503 = MagicMock(status=503, reason="Service Unavailable")
    fake_404 = MagicMock(status=404, reason="Not Found")

    partial_7001 = MagicMock()
    partial_7001.delete = AsyncMock()  # succeeds -> removed
    partial_7002 = MagicMock()
    partial_7002.delete = AsyncMock(
        side_effect=discord.NotFound(fake_404, "gone")
    )  # 404 -> removed
    partial_7003 = MagicMock()
    partial_7003.delete = AsyncMock(
        side_effect=discord.HTTPException(fake_503, "busy")
    )  # fails -> kept!

    old_transcript_ch.get_partial_message.side_effect = {
        7001: partial_7001,
        7002: partial_7002,
        7003: partial_7003,
    }.__getitem__

    flow.guild.get_channel.side_effect = {
        flow.channel.id: flow.channel,
        flow.transcript.id: flow.transcript,
        8099: old_transcript_ch,
    }.get
    flow.guild.fetch_channel = AsyncMock(side_effect=flow.guild.get_channel.side_effect)

    flow.ticket.transcript_message_ids = [7001, 7002, 7003]
    flow.ticket.transcript_channel_id_used = 8099

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 0
    # 7001 and 7002 removed; 7003 kept in DB; transcript_channel_id_used preserved.
    assert flow.ticket.transcript_message_ids == [7003]
    assert flow.ticket.transcript_channel_id_used == 8099
    # Did NOT repost to new transcript channel and did NOT close/delete.
    flow.transcript.send.assert_not_awaited()
    flow.channel.delete.assert_not_awaited()
    assert flow.ticket.status == TicketStatus.CLOSING.value
    # Lease released for next recovery tick.
    flow.release_claim.assert_awaited_once()
    assert flow.ticket.close_claim_token is None


@pytest.mark.asyncio
async def test_close_renews_lease_before_each_overwrite_write_and_dm_batch(
    closing_ticket_recovery, monkeypatch
) -> None:
    """P2: losing the lease mid-reconcile stops before the next overwrite write."""
    flow = closing_ticket_recovery
    renew_calls = 0

    async def _renew_twice_then_lose(_session, tid, claim_token, *, lease_seconds=120):
        nonlocal renew_calls
        renew_calls += 1
        # 1st renew: before reconcile; 2nd renew: before 1st overwrite write; 3rd: lease lost!
        if renew_calls <= 2:
            return flow.ticket
        return None

    monkeypatch.setattr(
        "shadow_bot.services.tickets.tickets_db.renew_closing_ticket_claim",
        _renew_twice_then_lose,
    )

    stats = await flow.service.run_recovery_tick()

    assert stats["resumed"] == 0
    # Only the 1st overwrite write ran before the 2nd write saw the lost lease and stopped.
    assert flow.channel.set_permissions.await_count == 1
    flow.transcript.send.assert_not_awaited()
    flow.channel.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_panel_republish_handles_edit_failure_notfound_and_stale_delete_failure() -> None:
    """P3: replace a page only on confirmed NotFound; persist each new page ID immediately;
    keep stale IDs in the stored list until deleted or confirmed NotFound.
    """
    bot = _make_fake_bot()
    cog = TicketsCog(bot)
    cog._require_manage_tickets = AsyncMock(return_value=Authority.GUILD_OWNER)  # type: ignore[method-assign]

    types_many = [_make_type_obj(uuid.uuid4()) for _ in range(130)]
    for i, t in enumerate(types_many):
        t.key = f"t{i:03d}"
        t.label = f"Type {i:03d}"

    guild = MagicMock(spec=discord.Guild, id=100)
    guild.me = MagicMock(spec=discord.Member, id=999)
    channel = MagicMock(spec=discord.TextChannel, id=7001)
    channel.mention = "#panel"
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True
    )

    interaction = MagicMock()
    interaction.guild = guild
    interaction.guild_id = 100
    interaction.user = SimpleNamespace(id=1)
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    settings = _make_settings_obj()
    settings.panel_channel_id = 7001
    settings.panel_message_ids = [1001, 1002]
    saved_snapshots: list[list[int]] = []

    async def _set_panel(_session, gid, cid, mids):
        settings.panel_channel_id = cid
        settings.panel_message_ids = list(mids)
        saved_snapshots.append(list(mids))
        return settings

    # 1. Transient 503 on editing page 1 -> must NOT send a replacement duplicate!
    fake_503 = MagicMock(status=503, reason="Service Unavailable")
    msg_1001 = MagicMock(id=1001)
    msg_1001.edit = AsyncMock(side_effect=discord.HTTPException(fake_503, "busy"))
    channel.fetch_message = AsyncMock(return_value=msg_1001)
    channel.send = AsyncMock()

    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.list_ticket_types",
            AsyncMock(return_value=types_many),
        ),
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_panel_location", _set_panel),
        patch("shadow_bot.cogs.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.tickets_panel.callback(cog, interaction, channel)

    channel.send.assert_not_awaited()
    assert settings.panel_message_ids == [1001, 1002]
    assert "failed to update" in interaction.response.send_message.call_args.args[0].lower()

    # 2. Confirmed NotFound on page 1 -> replaces page 1 and persists [2001, 1002] immediately,
    #    then fails deleting stale page 1002 (503) -> keeps 1002 in stored list!
    fake_404 = MagicMock(status=404, reason="Not Found")
    msg_1002 = MagicMock(id=1002)
    msg_1002.delete = AsyncMock(side_effect=discord.HTTPException(fake_503, "busy"))

    async def _fetch_msg(mid: int):
        if mid == 1001:
            raise discord.NotFound(fake_404, "Unknown Message")
        if mid == 1002:
            return msg_1002
        raise AssertionError(f"unexpected message id {mid}")

    channel.fetch_message = AsyncMock(side_effect=_fetch_msg)
    channel.send = AsyncMock(return_value=MagicMock(id=2001))
    saved_snapshots.clear()

    with (
        patch(
            "shadow_bot.cogs.tickets.tickets_db.list_ticket_types",
            AsyncMock(return_value=types_many[:3]),
        ),
        patch(
            "shadow_bot.cogs.tickets.tickets_db.get_ticket_settings",
            AsyncMock(return_value=settings),
        ),
        patch("shadow_bot.cogs.tickets.tickets_db.set_panel_location", _set_panel),
        patch("shadow_bot.cogs.tickets.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.tickets_panel.callback(cog, interaction, channel)

    channel.send.assert_awaited_once()
    # First save persisted [2001, 1002] immediately on send; final save kept stale 1002.
    assert saved_snapshots[0] == [2001, 1002]
    assert settings.panel_message_ids == [2001, 1002]
