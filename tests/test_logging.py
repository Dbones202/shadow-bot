"""Unit tests for audit & server-event logging domain, service, cog, and permissions."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from shadow_bot.cogs.logging_cog import AuditSearchPagerView, LoggingCog
from shadow_bot.cogs.permissions import CAPABILITY_CHOICES, PermissionsCog
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.history import AuditRow, PageWindow, format_audit_line
from shadow_bot.domain.logging import (
    AUDIT_EVENT_RETENTION_DAYS,
    BOT_MESSAGE_MAX_CHARS,
    CATEGORY_REGISTRY,
    DEFAULT_CURRENCY_STYLE,
    DEFAULT_ENABLED_CATEGORIES,
    EMBED_DESCRIPTION_LIMIT,
    EMBED_FIELD_LIMIT,
    SEARCH_MESSAGE_PREVIEW_CHARS,
    SERVER_LOG_RETENTION_DAYS,
    LogCategory,
    MessageContentMode,
    UnifiedAuditEntry,
    abbreviate_bot_message_content,
    abbreviate_bot_text,
    build_bot_action_embed_spec,
    build_server_event_embed_spec,
    content_for_storage,
    format_unified_audit_line,
    is_category_enabled,
    is_channel_ignored,
    render_message_content_fields,
    retention_cutoffs,
    truncate_text,
)
from shadow_bot.domain.permissions import (
    CAPABILITY_LABELS,
    DENIED_GRANT,
    LIMITED_CAPABILITIES,
    UNLIMITED_GRANT,
    Capability,
)
from shadow_bot.services.audit_log import AuditLogService, CachedLogSettings

NOW = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)


# --- Pure domain tests (D1–D4, retention, truncation, formatting) ------------


def test_category_registry_defaults_match_d1() -> None:
    expected = frozenset({LogCategory.BOT_ACTIONS, LogCategory.MEMBERS, LogCategory.MODERATION})
    assert expected == DEFAULT_ENABLED_CATEGORIES
    assert CATEGORY_REGISTRY[LogCategory.BOT_ACTIONS].storage_always_on is True
    for off_cat in (LogCategory.MESSAGES, LogCategory.SERVER, LogCategory.VOICE):
        assert CATEGORY_REGISTRY[off_cat].default_enabled is False
        assert off_cat not in DEFAULT_ENABLED_CATEGORIES


def test_is_category_enabled_and_ignored_channel_filtering() -> None:
    enabled = ["bot_actions", "members"]
    assert is_category_enabled(LogCategory.BOT_ACTIONS, enabled) is True
    assert is_category_enabled(LogCategory.MESSAGES, enabled) is False

    ignored = [100, 200]
    assert is_channel_ignored(100, ignored) is True
    assert is_channel_ignored(300, ignored) is False
    assert is_channel_ignored(None, ignored) is False


def test_bot_message_abbreviation_truncates_and_counts_attachments_d4() -> None:
    short = "hello bot"
    assert abbreviate_bot_text(short) == short

    long_text = "x" * (BOT_MESSAGE_MAX_CHARS + 50)
    abbr = abbreviate_bot_text(long_text)
    assert abbr is not None
    assert abbr == ("x" * BOT_MESSAGE_MAX_CHARS) + "…"
    assert len(abbr) == BOT_MESSAGE_MAX_CHARS + 1

    payload = {
        "content": long_text,
        "attachments": ["https://cdn.example/1.png", "https://cdn.example/2.png"],
    }
    abbreviated = abbreviate_bot_message_content(payload)
    assert abbreviated is not None
    assert abbreviated["content"] == ("x" * BOT_MESSAGE_MAX_CHARS) + "…"
    assert "attachments" not in abbreviated
    assert abbreviated["attachment_count"] == 2
    assert abbreviated["abbreviated"] is True


def test_content_mode_storage_and_rendering_d2() -> None:
    raw = {"before": "old text", "after": "new text"}
    assert content_for_storage(MessageContentMode.DATABASE, raw) == raw
    assert content_for_storage(MessageContentMode.CHANNEL, raw) is None

    db_fields = render_message_content_fields(MessageContentMode.DATABASE, "message_edit", raw, {})
    assert db_fields == [("Content", "Content stored — see `/audit search`.")]

    ch_fields = render_message_content_fields(MessageContentMode.CHANNEL, "message_edit", raw, {})
    assert ch_fields == [("Before", "old text"), ("After", "new text")]

    unavail_fields = render_message_content_fields(
        MessageContentMode.CHANNEL, "message_delete", None, {"content_unavailable": True}
    )
    assert len(unavail_fields) == 1
    assert "unavailable" in unavail_fields[0][1].lower()


def test_embed_truncation_respects_discord_limits() -> None:
    huge = "A" * 5000
    assert len(truncate_text(huge, EMBED_DESCRIPTION_LIMIT)) == EMBED_DESCRIPTION_LIMIT
    assert truncate_text(huge, EMBED_DESCRIPTION_LIMIT).endswith("…")
    assert len(truncate_text(huge, EMBED_FIELD_LIMIT)) == EMBED_FIELD_LIMIT
    assert truncate_text(huge, EMBED_FIELD_LIMIT).endswith("…")

    spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=99,
        details={"message_id": 123},
        content={"content": huge},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert len(spec.description) <= EMBED_DESCRIPTION_LIMIT
    assert len(spec.fields) == 1
    assert len(spec.fields[0][1]) == EMBED_FIELD_LIMIT
    assert spec.fields[0][1].endswith("…")

    bot_spec = build_bot_action_embed_spec(
        AuditRow(
            event_type="media_issue_reported",
            succeeded=True,
            details={"title": "Movie", "issue": huge},
            created_at=NOW,
            actor_user_id=7,
        )
    )
    assert len(bot_spec.description) <= EMBED_DESCRIPTION_LIMIT


def test_retention_cutoff_arithmetic_d3() -> None:
    server_cutoff, audit_cutoff = retention_cutoffs(NOW)
    assert server_cutoff == NOW - timedelta(days=SERVER_LOG_RETENTION_DAYS)
    assert audit_cutoff == NOW - timedelta(days=AUDIT_EVENT_RETENTION_DAYS)
    assert (NOW - server_cutoff).days == 15
    assert (NOW - audit_cutoff).days == 365

    # Naive UTC input is normalized to UTC.
    naive = datetime(2026, 12, 11, 18, 0)
    s2, a2 = retention_cutoffs(naive)
    assert s2 == server_cutoff
    assert a2 == audit_cutoff


def test_unified_audit_line_formatting_and_database_content_preview() -> None:
    long_msg = "m" * (SEARCH_MESSAGE_PREVIEW_CHARS + 50)
    entry = UnifiedAuditEntry(
        source="server_event",
        category="messages",
        event_type="message_delete",
        created_at=NOW,
        subject_user_id=42,
        channel_id=99,
        details={"is_bot": False},
        content={"content": long_msg},
    )
    db_line = format_unified_audit_line(entry, content_mode=MessageContentMode.DATABASE)
    assert "<t:" in db_line
    assert "…" in db_line
    assert "m" * (SEARCH_MESSAGE_PREVIEW_CHARS - 1) in db_line

    ch_line = format_unified_audit_line(entry, content_mode=MessageContentMode.CHANNEL)
    assert "mmmm" not in ch_line

    bot_row = AuditRow(
        event_type="logging_config_changed",
        succeeded=True,
        details={"setting": "message_content_mode", "old": "database", "new": "channel"},
        created_at=NOW,
        actor_user_id=10,
    )
    formatted = format_audit_line(bot_row, DEFAULT_CURRENCY_STYLE)
    assert "Logging config changed" in formatted
    assert "database" in formatted and "channel" in formatted


# --- Capability & PermissionsCog tests ---------------------------------------


@pytest.fixture(autouse=True)
def _default_insert_mode_and_lease():
    """Default stubs for the authoritative D2 read and the per-send lease check.

    ``read_content_mode_for_insert`` returning ``None`` means "no committed row", so the
    service falls back to its cached mode; the lease check succeeds unless a test overrides it.
    """
    with (
        patch(
            "shadow_bot.services.audit_log.logging_db.read_content_mode_for_insert",
            AsyncMock(return_value=None),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.renew_audit_event_lease",
            AsyncMock(return_value=NOW),
        ),
    ):
        yield


def _make_bot(*, enable_members_intent: bool = True, enable_message_content_intent: bool = True):
    class _SessionCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *exc):
            return False

    class _Sessions:
        def __call__(self):
            return _SessionCM()

        def begin(self):
            return _SessionCM()

    return SimpleNamespace(
        settings=SimpleNamespace(
            bot_owner_ids=frozenset({999}),
            enable_members_intent=enable_members_intent,
            enable_message_content_intent=enable_message_content_intent,
            media_log_channel_id=None,
        ),
        database=SimpleNamespace(sessions=_Sessions()),
        get_channel=MagicMock(return_value=None),
        fetch_channel=AsyncMock(return_value=None),
        user=SimpleNamespace(id=55555),
    )


def test_manage_logging_capability_registered_and_not_limited() -> None:
    assert Capability.MANAGE_LOGGING == "manage_logging"
    assert CAPABILITY_LABELS[Capability.MANAGE_LOGGING] == "Manage logging"
    assert Capability.MANAGE_LOGGING not in LIMITED_CAPABILITIES
    assert any(c.value == "manage_logging" for c in CAPABILITY_CHOICES)


@pytest.mark.asyncio
async def test_permissions_grant_rejects_numeric_limits_for_manage_logging() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        user=SimpleNamespace(id=1, roles=[]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    role = SimpleNamespace(id=50, mention="<@&50>", is_default=lambda: False)
    choice = SimpleNamespace(name="Manage logging", value="manage_logging")

    with (
        patch(
            "shadow_bot.cogs.permissions.economy.get_settings",
            AsyncMock(return_value=SimpleNamespace(guild_id=100)),
        ),
        patch(
            "shadow_bot.cogs.permissions.permissions_db.grant_capability",
            AsyncMock(),
        ) as grant_mock,
    ):
        await cog.grant.callback(cog, interaction, role, choice, per_action_limit="500")

    grant_mock.assert_not_awaited()
    msg = interaction.response.send_message.await_args.args[0]
    assert "does not use numeric limits" in msg


@pytest.mark.asyncio
async def test_permissions_grant_accepts_manage_logging_without_limits() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        user=SimpleNamespace(id=1, roles=[]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    role = SimpleNamespace(id=50, mention="<@&50>", is_default=lambda: False)
    choice = SimpleNamespace(name="Manage logging", value="manage_logging")

    with (
        patch(
            "shadow_bot.cogs.permissions.economy.get_settings",
            AsyncMock(return_value=SimpleNamespace(guild_id=100)),
        ),
        patch(
            "shadow_bot.cogs.permissions.permissions_db.grant_capability",
            AsyncMock(),
        ) as grant_mock,
    ):
        await cog.grant.callback(cog, interaction, role, choice)

    grant_mock.assert_awaited_once()
    assert grant_mock.await_args.kwargs["capability"] is Capability.MANAGE_LOGGING


# --- LoggingCog & AuditLogService tests --------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_name", "kwargs"),
    [
        ("status", {}),
        ("enable", {"category": "messages"}),
        ("disable", {"category": "messages"}),
        ("channel", {"category": "messages"}),
        ("setup_channel", {}),
        ("content_mode", {"mode": discord.app_commands.Choice(name="Channel", value="channel")}),
        ("ignore_channel", {"channel": SimpleNamespace(id=123)}),
        ("unignore_channel", {"channel": SimpleNamespace(id=123)}),
        ("media_channel", {}),
        ("search", {}),
    ],
)
async def test_logging_commands_refuse_non_owner_without_manage_logging(
    command_name: str, kwargs: dict
) -> None:
    bot = _make_bot()
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        user=SimpleNamespace(id=42, roles=[]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    resolve = AsyncMock(return_value=(Authority.NONE, DENIED_GRANT))
    with patch("shadow_bot.cogs.logging_cog.resolve_capability", resolve):
        command = getattr(cog, command_name)
        await command.callback(cog, interaction, **kwargs)

    capability = Capability.VIEW_AUDIT if command_name == "search" else Capability.MANAGE_LOGGING
    resolve.assert_awaited_once_with(bot, interaction, capability)
    assert CAPABILITY_LABELS[capability] in interaction.response.send_message.await_args.args[0]
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


def test_logging_and_audit_groups_have_no_default_permissions() -> None:
    for group in (LoggingCog.logging_group, LoggingCog.audit_group):
        assert group.guild_only
        assert group.default_permissions is None


@pytest.mark.asyncio
async def test_permissions_list_and_check_display_manage_logging_without_limits() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    role = SimpleNamespace(id=123)
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        user=SimpleNamespace(id=42, display_name="Moderator", roles=[role]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    with (
        patch.object(cog, "_authorise", AsyncMock(return_value=(None, Authority.DELEGATED))),
        patch(
            "shadow_bot.cogs.permissions.permissions_db.list_grants",
            AsyncMock(return_value=[SimpleNamespace(role_id=123, capability="manage_logging")]),
        ),
        patch("shadow_bot.cogs.permissions.economy.get_settings", AsyncMock(return_value=None)),
        patch(
            "shadow_bot.cogs.permissions.permissions_db.effective_grants_for_roles",
            AsyncMock(return_value={Capability.MANAGE_LOGGING: UNLIMITED_GRANT}),
        ),
    ):
        await cog.list_grants.callback(cog, interaction)
        await cog.check.callback(cog, interaction)

    descriptions = [
        call.kwargs["embed"].description
        for call in interaction.response.send_message.await_args_list
    ]
    assert descriptions == ["<@&123>\n• **Manage logging**", "• **Manage logging**"]


@pytest.mark.asyncio
async def test_logging_setup_uses_private_channel_overwrites() -> None:
    cog = LoggingCog(_make_bot())  # type: ignore[arg-type]
    everyone, owner, bot_member, auditor = (discord.Object(id) for id in range(1, 5))
    created = SimpleNamespace(id=123, mention="<#123>")
    guild = SimpleNamespace(
        id=100,
        owner_id=owner.id,
        owner=owner,
        default_role=everyone,
        me=bot_member,
        get_role=MagicMock(return_value=auditor),
        create_text_channel=AsyncMock(return_value=created),
    )
    interaction = SimpleNamespace(
        guild_id=guild.id,
        guild=guild,
        user=owner,
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    route = AsyncMock(return_value=(SimpleNamespace(enabled_categories=["members"]), {}))
    with (
        patch(
            "shadow_bot.cogs.logging_cog.permissions_db.list_grants",
            AsyncMock(return_value=[SimpleNamespace(role_id=auditor.id)]),
        ) as list_grants,
        patch("shadow_bot.cogs.logging_cog.logging_db.route_enabled_categories_to_channel", route),
        patch("shadow_bot.cogs.logging_cog.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.setup_channel.callback(cog, interaction)

    assert list_grants.await_args.kwargs == {"capability": Capability.VIEW_AUDIT}
    channel_kwargs = guild.create_text_channel.await_args.kwargs
    assert channel_kwargs["name"] == "audit-logs"
    overwrites = channel_kwargs["overwrites"]
    assert overwrites == {
        everyone: discord.PermissionOverwrite(view_channel=False),
        owner: discord.PermissionOverwrite(view_channel=True),
        bot_member: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, embed_links=True, attach_files=True
        ),
        auditor: discord.PermissionOverwrite(view_channel=True, send_messages=False),
    }
    assert route.await_args.args[1:] == (guild.id, created.id)


@pytest.mark.asyncio
async def test_cache_fill_cannot_restore_settings_invalidated_during_read() -> None:
    import asyncio

    service = AuditLogService(_make_bot())  # type: ignore[arg-type]
    guild_id = 100
    stale = SimpleNamespace(
        enabled_categories=["messages"],
        category_channels={},
        message_content_mode="database",
        ignored_channel_ids=[],
        media_log_channel_id=None,
    )
    latest = SimpleNamespace(
        enabled_categories=["messages"],
        category_channels={},
        message_content_mode="channel",
        ignored_channel_ids=[],
        media_log_channel_id=None,
    )

    started = asyncio.Event()
    release = asyncio.Event()

    async def read_settings(_session, _guild_id: int):
        if read.await_count == 1:
            started.set()
            await release.wait()
            return stale  # Read started before the mode switch committed.
        return latest

    read = AsyncMock(side_effect=read_settings)
    with patch("shadow_bot.services.audit_log.logging_db.get_or_create_log_settings", read):
        task = asyncio.create_task(service.get_settings(guild_id))
        await started.wait()
        # Mode switch to `channel` commits mid-read and bumps generation.
        service.invalidate(guild_id)
        release.set()
        first_result = await task

    assert first_result.message_content_mode is MessageContentMode.CHANNEL
    assert read.await_count == 2
    # Subsequent call hits the refreshed cache without another DB read.
    with patch("shadow_bot.services.audit_log.logging_db.get_or_create_log_settings", read):
        cached_result = await service.get_settings(guild_id)
    assert cached_result.message_content_mode is MessageContentMode.CHANNEL
    assert read.await_count == 2


@pytest.mark.asyncio
async def test_audit_search_title_fits_discord_limit_for_free_text_filter() -> None:
    cog = LoggingCog(_make_bot())  # type: ignore[arg-type]
    with (
        patch.object(
            cog.service, "get_settings", AsyncMock(return_value=CachedLogSettings.defaults())
        ),
        patch("shadow_bot.cogs.logging_cog.economy_db.get_settings", AsyncMock(return_value=None)),
        patch(
            "shadow_bot.cogs.logging_cog.logging_db.search_unified_audit",
            AsyncMock(return_value=([], 0)),
        ),
    ):
        embed, _ = await cog._build_search_embed(
            guild_id=100,
            category=None,
            subject_id=None,
            actor_id=None,
            event_type="x" * 300,
            days=7,
            page=1,
        )

    assert embed.title is not None
    assert len(embed.title) <= 256


@pytest.mark.asyncio
@pytest.mark.parametrize(("ignored", "expected"), [(1, 0), (None, 1)])
async def test_voice_move_honors_ignored_source_channel(ignored: int | None, expected: int) -> None:
    cog = LoggingCog(_make_bot())  # type: ignore[arg-type]
    settings = CachedLogSettings(
        enabled_categories=frozenset({"voice"}),
        category_channels={},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset({ignored} if ignored is not None else ()),
        media_log_channel_id=None,
    )
    member = SimpleNamespace(id=1, guild=SimpleNamespace(id=100))
    before = SimpleNamespace(channel=SimpleNamespace(id=1))
    after = SimpleNamespace(channel=SimpleNamespace(id=2))
    record = AsyncMock()
    with (
        patch.object(cog.service, "get_settings", AsyncMock(return_value=settings)),
        patch.object(cog.service, "record_server_event", record),
    ):
        await cog.on_voice_state_update(member, before, after)

    assert record.await_count == expected


@pytest.mark.asyncio
async def test_logging_disable_bot_actions_explains_db_storage_stays_on() -> None:
    bot = _make_bot()
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        user=SimpleNamespace(id=1, roles=[]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with (
        patch(
            "shadow_bot.cogs.logging_cog.resolve_capability",
            AsyncMock(return_value=(Authority.GUILD_OWNER, UNLIMITED_GRANT)),
        ),
        patch(
            "shadow_bot.cogs.logging_cog.logging_db.set_category_enabled",
            AsyncMock(return_value=(SimpleNamespace(), True)),
        ),
        patch(
            "shadow_bot.cogs.logging_cog.logging_db.record_bot_audit_event",
            AsyncMock(),
        ) as audit_mock,
    ):
        await cog.disable.callback(cog, interaction, "bot_actions")

    audit_mock.assert_awaited_once()
    reply = interaction.response.send_message.await_args.args[0]
    assert "cannot be disabled for database storage" in reply


@pytest.mark.asyncio
async def test_logging_status_warns_when_members_intent_disabled() -> None:
    bot = _make_bot(enable_members_intent=False, enable_message_content_intent=False)
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    me = SimpleNamespace(guild_permissions=SimpleNamespace(view_audit_log=False))
    interaction = SimpleNamespace(
        guild_id=100,
        guild=SimpleNamespace(owner_id=1, me=me),
        user=SimpleNamespace(id=1, roles=[]),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with (
        patch(
            "shadow_bot.cogs.logging_cog.resolve_capability",
            AsyncMock(return_value=(Authority.GUILD_OWNER, UNLIMITED_GRANT)),
        ),
        patch.object(
            cog.service, "ensure_settings", AsyncMock(return_value=CachedLogSettings.defaults())
        ),
    ):
        await cog.status.callback(cog, interaction)

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    field_text = " ".join(f.value for f in embed.fields)
    assert "ENABLE_MEMBERS_INTENT" in field_text
    assert "member-leave anonymization" in field_text
    assert "timeout fallback" in field_text
    assert "kicks will appear as member leaves and moderation actors are unknown" in field_text
    assert "15 days" in (embed.footer.text or "")
    assert "365 days" in (embed.footer.text or "")


@pytest.mark.asyncio
async def test_audit_search_pager_rechecks_capability_and_invoker() -> None:
    bot = _make_bot()
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    view = AuditSearchPagerView(
        cog,
        viewer_id=10,
        guild_id=100,
        category=None,
        subject_id=None,
        actor_id=None,
        event_type=None,
        days=7,
        window=PageWindow(page=1, total_pages=2, total_items=15, offset=0, limit=10),
    )

    other_ix = SimpleNamespace(
        user=SimpleNamespace(id=99),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    assert await view.interaction_check(other_ix) is False

    revoked_ix = SimpleNamespace(
        user=SimpleNamespace(id=10),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    with patch(
        "shadow_bot.cogs.logging_cog.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        assert await view.interaction_check(revoked_ix) is False


@pytest.mark.asyncio
async def test_service_record_server_event_respects_enabled_ignored_and_send_errors() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    guild = SimpleNamespace(id=100)

    settings = CachedLogSettings(
        enabled_categories=frozenset({"members", "messages"}),
        category_channels={"members": 555},
        message_content_mode=MessageContentMode.CHANNEL,
        ignored_channel_ids=frozenset({888}),
        media_log_channel_id=None,
    )

    bad_channel = MagicMock(spec=discord.TextChannel)
    bad_channel.send = AsyncMock(
        side_effect=discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "no")
    )
    bot.get_channel = MagicMock(return_value=bad_channel)

    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.get_or_create_log_settings",
            AsyncMock(),
        ) as ensure_mock,
        patch(
            "shadow_bot.services.audit_log.logging_db.insert_server_log_event",
            AsyncMock(),
        ) as insert_mock,
    ):
        # Disabled category skipped.
        assert await service.record_server_event(guild, LogCategory.VOICE, "voice_join") is False
        # Ignored channel skipped.
        assert (
            await service.record_server_event(
                guild, LogCategory.MESSAGES, "message_delete", channel_id=888
            )
            is False
        )
        assert insert_mock.await_count == 0
        assert ensure_mock.await_count == 0

        # Enabled category persists even if channel send raises HTTPException.
        assert (
            await service.record_server_event(
                guild, LogCategory.MEMBERS, "member_join", subject_id=42
            )
            is True
        )
        assert ensure_mock.await_count == 1
        assert insert_mock.await_count == 1
        assert insert_mock.await_args.kwargs.get("ensure_parent") is False
        assert bad_channel.send.await_count == 1
        allowed = bad_channel.send.await_args.kwargs["allowed_mentions"]
        assert allowed.to_dict() == discord.AllowedMentions.none().to_dict()

        # Second accepted event for the same guild skips get_or_create_log_settings.
        assert (
            await service.record_server_event(
                guild, LogCategory.MEMBERS, "member_join", subject_id=43
            )
            is True
        )
        assert ensure_mock.await_count == 1
        assert insert_mock.await_count == 2


@pytest.mark.asyncio
async def test_outbox_marks_posted_after_three_failures() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    event_id = uuid.uuid4()
    fake_event = SimpleNamespace(
        id=event_id,
        guild_id=100,
        event_type="logging_config_changed",
        succeeded=True,
        details={"setting": "mode", "old": "a", "new": "b"},
        created_at=NOW,
    )
    settings = CachedLogSettings(
        enabled_categories=frozenset({"bot_actions"}),
        category_channels={"bot_actions": 555},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )

    mark_mock = AsyncMock(return_value=1)
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch.object(service, "_send_embed", AsyncMock(return_value=False)),
        patch(
            "shadow_bot.services.audit_log.economy_db.get_settings",
            AsyncMock(return_value=None),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.claim_unposted_audit_events",
            AsyncMock(return_value=[(fake_event, 1, None)]),
        ),
        patch("shadow_bot.services.audit_log.logging_db.mark_audit_events_posted", mark_mock),
    ):
        assert await service.flush_outbox_batch() == 0  # attempt 1
        assert await service.flush_outbox_batch() == 0  # attempt 2
        assert await service.flush_outbox_batch() == 1  # attempt 3 -> gives up & marks posted
        mark_mock.assert_awaited_once()
        assert mark_mock.await_args.args[1] == [event_id]


def test_channel_mode_long_content_attaches_full_utf8_text_file() -> None:
    short_spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 999},
        content={"content": "short message"},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert short_spec.attachment is None

    long_before = "A" * 1200 + " — café"
    long_after = "B" * 1500 + " — naïve"
    edit_spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_edit",
        actor_user_id=42,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 12345},
        content={"before": long_before, "after": long_after},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert edit_spec.attachment is not None
    assert edit_spec.attachment.filename == "message-12345.txt"
    assert long_before in edit_spec.attachment.content
    assert long_after in edit_spec.attachment.content
    assert "Before:" in edit_spec.attachment.content
    assert "After:" in edit_spec.attachment.content
    for _, val, _ in edit_spec.fields:
        assert len(val) <= 1024

    delete_spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 54321},
        content={"content": long_before},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert delete_spec.attachment is not None
    assert delete_spec.attachment.filename == "message-54321.txt"
    assert long_before in delete_spec.attachment.content

    db_spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 54321},
        content={"content": long_before},
        content_mode=MessageContentMode.DATABASE,
    )
    assert db_spec.attachment is None


@pytest.mark.asyncio
async def test_service_send_embed_attaches_discord_file_for_long_channel_content() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    bot.get_channel = MagicMock(return_value=channel)

    long_text = "X" * 1300 + " 🚀"
    spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 777},
        content={"content": long_text},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert await service._send_embed(555, spec) is True
    channel.send.assert_awaited_once()
    sent_file = channel.send.await_args.kwargs.get("file")
    assert isinstance(sent_file, discord.File)
    assert sent_file.filename == "message-777.txt"
    payload_text = sent_file.fp.read().decode("utf-8")
    assert long_text in payload_text


@pytest.mark.asyncio
async def test_logging_setters_lock_settings_row_for_update() -> None:
    from shadow_bot.db import logging as logging_db

    fake_row = SimpleNamespace(
        enabled_categories=["members"],
        category_channels={},
        message_content_mode="database",
        ignored_channel_ids=[],
        media_log_channel_id=None,
    )
    getter = AsyncMock(return_value=fake_row)
    with patch("shadow_bot.db.logging.get_or_create_log_settings", getter):
        await logging_db.set_category_enabled(MagicMock(), 100, LogCategory.MESSAGES, enabled=True)
        await logging_db.set_category_channel(MagicMock(), 100, LogCategory.MESSAGES, 555)
        await logging_db.add_ignored_channel(MagicMock(), 100, 999)
        await logging_db.remove_ignored_channel(MagicMock(), 100, 999)

    assert getter.await_count == 4
    for call in getter.await_args_list:
        assert call.kwargs.get("lock") is True

    # Also verify get_or_create_log_settings(lock=True) issues a FOR UPDATE select.
    executed_stmts: list[object] = []

    class _FakeResult:
        def scalar_one(self) -> object:
            return fake_row

    async def _fake_execute(stmt: object) -> _FakeResult:
        executed_stmts.append(stmt)
        return _FakeResult()

    fake_session = SimpleNamespace(execute=AsyncMock(side_effect=_fake_execute))
    with patch("shadow_bot.db.logging.ensure_guild_settings", AsyncMock()):
        row = await logging_db.get_or_create_log_settings(fake_session, 100, lock=True)  # type: ignore[arg-type]
    assert row is fake_row
    select_stmt = executed_stmts[-1]
    assert "FOR UPDATE" in str(select_stmt)


def test_store_audit_event_types_and_renderers() -> None:
    from shadow_bot.domain.amounts import CurrencyStyle
    from shadow_bot.domain.history import AuditRow, format_audit_line
    from shadow_bot.domain.logging import category_for_event_type

    assert category_for_event_type("store_purchase") is LogCategory.BOT_ACTIONS
    assert category_for_event_type("store_use") is LogCategory.BOT_ACTIONS

    style = CurrencyStyle(symbol="$", singular="coin", plural="coins")
    buy_line = format_audit_line(
        AuditRow(
            event_type="store_purchase",
            succeeded=True,
            details={"item_name": "VIP Pass", "quantity": 2, "total_cost": 500},
            created_at=NOW,
            actor_user_id=42,
            subject_user_id=42,
        ),
        style,
    )
    assert "Store purchase" in buy_line
    assert "<@42>" in buy_line
    assert "2× VIP Pass" in buy_line
    assert "500" in buy_line

    use_line = format_audit_line(
        AuditRow(
            event_type="store_use",
            succeeded=True,
            details={"item_name": "VIP Pass", "quantity": 1, "effect_type": "grant_role"},
            created_at=NOW,
            actor_user_id=42,
            subject_user_id=42,
        ),
        style,
    )
    assert "Store item used" in use_line
    assert "<@42>" in use_line
    assert "VIP Pass" in use_line


@pytest.mark.asyncio
async def test_store_purchase_and_consume_record_bot_audit_events() -> None:
    from shadow_bot.db import store as store_db

    item_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4(), cash=1000)
    item = SimpleNamespace(
        id=item_id,
        guild_id=100,
        name="Banner",
        price=100,
        stock=5,
        enabled=True,
        effect_type="announce",
        effect_data={"message": "hi"},
    )
    inv = SimpleNamespace(account_id=account.id, item_id=item_id, quantity=2)

    buy_results = [
        SimpleNamespace(scalar_one_or_none=lambda: item),
        SimpleNamespace(scalar_one_or_none=lambda: inv),
    ]
    buy_session = SimpleNamespace(
        execute=AsyncMock(side_effect=buy_results),
        add=MagicMock(),
    )
    audit_mock = AsyncMock()
    with (
        patch("shadow_bot.db.store.get_or_create_account", AsyncMock(return_value=account)),
        patch("shadow_bot.db.store.record_bot_audit_event", audit_mock),
    ):
        await store_db.purchase(buy_session, 100, 42, item_id, 1)  # type: ignore[arg-type]

    audit_mock.assert_awaited_once()
    assert audit_mock.await_args.args[0] is buy_session
    assert audit_mock.await_args.kwargs["event_type"] == "store_purchase"
    assert audit_mock.await_args.kwargs["actor_user_id"] == 42

    use_results = [
        SimpleNamespace(scalar_one_or_none=lambda: item),
        SimpleNamespace(scalar_one_or_none=lambda: inv),
    ]
    use_session = SimpleNamespace(
        execute=AsyncMock(side_effect=use_results),
        add=MagicMock(),
        delete=AsyncMock(),
    )
    audit_mock.reset_mock()
    with (
        patch("shadow_bot.db.store.get_or_create_account", AsyncMock(return_value=account)),
        patch("shadow_bot.db.store.record_bot_audit_event", audit_mock),
    ):
        await store_db.consume_item(use_session, 100, 42, item_id)  # type: ignore[arg-type]

    audit_mock.assert_awaited_once()
    assert audit_mock.await_args.args[0] is use_session
    assert audit_mock.await_args.kwargs["event_type"] == "store_use"
    assert audit_mock.await_args.kwargs["actor_user_id"] == 42


@pytest.mark.asyncio
async def test_search_unified_audit_actor_filter_includes_metadata_fallback_sql() -> None:
    from sqlalchemy.dialects import postgresql

    from shadow_bot.db import logging as logging_db

    captured: list[object] = []

    class _ZeroCount:
        def scalar_one(self) -> int:
            return 0

    async def _fake_execute(stmt: object) -> _ZeroCount:
        captured.append(stmt)
        return _ZeroCount()

    fake_session = SimpleNamespace(execute=AsyncMock(side_effect=_fake_execute))
    entries, total = await logging_db.search_unified_audit(
        fake_session,  # type: ignore[arg-type]
        100,
        category="bot_actions",
        actor_user_id=42,
    )
    assert entries == []
    assert total == 0
    compiled = str(captured[0].compile(dialect=postgresql.dialect()))  # type: ignore[union-attr]
    assert "actor_user_id" in compiled
    assert "coalesce" in compiled.lower()
    assert "metadata ->>" in compiled.lower()


@pytest.mark.asyncio
async def test_outbox_marks_each_event_immediately_after_send_and_drains_up_to_ten_batches() -> (
    None
):
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    settings = CachedLogSettings(
        enabled_categories=frozenset({"bot_actions"}),
        category_channels={"bot_actions": 555},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )

    def _ev(idx: int):
        return (
            SimpleNamespace(
                id=uuid.uuid4(),
                guild_id=100,
                event_type="media_requested",
                succeeded=True,
                details={"title": f"Movie {idx}"},
                created_at=NOW,
            ),
            1,
            None,
        )

    # First verify per-event marking: 2 events in one batch -> 2 separate mark calls.
    e1, e2 = _ev(1), _ev(2)
    mark_mock = AsyncMock(return_value=1)
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch.object(service, "_send_embed", AsyncMock(return_value=True)),
        patch(
            "shadow_bot.services.audit_log.economy_db.get_settings",
            AsyncMock(return_value=None),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.claim_unposted_audit_events",
            AsyncMock(return_value=[e1, e2]),
        ),
        patch("shadow_bot.services.audit_log.logging_db.mark_audit_events_posted", mark_mock),
    ):
        assert await service.flush_outbox_batch(batch_size=2) == 2
        assert mark_mock.await_count == 2
        assert mark_mock.await_args_list[0].args[1] == [e1[0].id]
        assert mark_mock.await_args_list[1].args[1] == [e2[0].id]

    # Second verify flush_outbox caps at 10 batches per tick when backlog stays full.
    claim_mock = AsyncMock(side_effect=lambda _s, limit=25: [_ev(i) for i in range(limit)])
    mark_mock.reset_mock()
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch.object(service, "_send_embed", AsyncMock(return_value=True)),
        patch(
            "shadow_bot.services.audit_log.economy_db.get_settings",
            AsyncMock(return_value=None),
        ),
        patch("shadow_bot.services.audit_log.logging_db.claim_unposted_audit_events", claim_mock),
        patch("shadow_bot.services.audit_log.logging_db.mark_audit_events_posted", mark_mock),
    ):
        total = await service.flush_outbox(batch_size=2, max_batches=10)
        assert total == 20
        assert claim_mock.await_count == 10


def test_diff_channel_detects_overwrite_content_changes_with_same_count() -> None:
    from shadow_bot.cogs.logging_cog import _diff_channel

    role = discord.Object(id=123)
    before = SimpleNamespace(
        name="general",
        topic="hi",
        category_id=1,
        category=SimpleNamespace(name="Text"),
        nsfw=False,
        slowmode_delay=0,
        overwrites={role: discord.PermissionOverwrite(send_messages=True)},
    )
    after = SimpleNamespace(
        name="general",
        topic="hi",
        category_id=1,
        category=SimpleNamespace(name="Text"),
        nsfw=False,
        slowmode_delay=0,
        overwrites={role: discord.PermissionOverwrite(send_messages=False)},
    )
    changes = _diff_channel(before, after)  # type: ignore[arg-type]
    assert "overwrites" in changes
    assert "updated" in str(changes["overwrites"]["after"])


@pytest.mark.asyncio
async def test_attachment_only_message_edit_is_logged_and_rendered() -> None:
    bot = _make_bot(enable_message_content_intent=True)
    guild = SimpleNamespace(id=100)
    bot.get_guild = MagicMock(return_value=guild)
    cog = LoggingCog(bot)  # type: ignore[arg-type]

    cached = SimpleNamespace(
        author=SimpleNamespace(id=42, bot=False),
        content="same text",
        attachments=[SimpleNamespace(url="https://cdn.example/old.png")],
    )
    payload = SimpleNamespace(
        guild_id=100,
        channel_id=200,
        message_id=300,
        cached_message=cached,
        data={"content": "same text", "attachments": []},
    )
    record_mock = AsyncMock()
    with (
        patch.object(cog.service, "is_configured_log_channel", AsyncMock(return_value=False)),
        patch.object(cog.service, "record_server_event", record_mock),
    ):
        await cog.on_raw_message_edit(payload)  # type: ignore[arg-type]

    record_mock.assert_awaited_once()
    content = record_mock.await_args.kwargs["content"]
    assert content["attachments_before"] == ["https://cdn.example/old.png"]
    assert content["attachments_after"] == []

    fields = dict(
        render_message_content_fields(
            MessageContentMode.CHANNEL, "message_edit", content, {"message_id": 300}
        )
    )
    assert "Attachments" in fields
    assert "https://cdn.example/old.png" in fields["Attachments"]


@pytest.mark.asyncio
async def test_log_channel_filter_skips_only_own_posts_and_handles_db_errors() -> None:
    from sqlalchemy.exc import OperationalError

    bot = _make_bot(enable_message_content_intent=True)
    bot.user = SimpleNamespace(id=999, bot=True)
    guild = SimpleNamespace(id=100)
    bot.get_guild = MagicMock(return_value=guild)
    cog = LoggingCog(bot)  # type: ignore[arg-type]

    # Record an uncached bot post ID as if _send_embed sent it.
    cog.service._record_posted_message(SimpleNamespace(id=7001))

    record_mock = AsyncMock()
    with (
        patch.object(cog.service, "is_configured_log_channel", AsyncMock(return_value=True)),
        patch.object(cog.service, "record_server_event", record_mock),
    ):
        # 1) Cached message by Shadow Bot in log channel -> skipped.
        own_cached = SimpleNamespace(
            author=SimpleNamespace(id=999, bot=True), content="log embed", attachments=[]
        )
        await cog.on_raw_message_edit(
            SimpleNamespace(
                guild_id=100,
                channel_id=555,
                message_id=1,
                cached_message=own_cached,
                data={"content": "log embed updated"},
            )  # type: ignore[arg-type]
        )
        await cog.on_raw_message_delete(
            SimpleNamespace(guild_id=100, channel_id=555, message_id=2, cached_message=own_cached)  # type: ignore[arg-type]
        )

        # 2) Uncached message whose id was posted by Shadow Bot -> skipped.
        await cog.on_raw_message_delete(
            SimpleNamespace(guild_id=100, channel_id=555, message_id=7001, cached_message=None)  # type: ignore[arg-type]
        )
        await cog.on_raw_bulk_message_delete(
            SimpleNamespace(guild_id=100, channel_id=555, message_ids={7001}, cached_messages=())  # type: ignore[arg-type]
        )
        assert record_mock.await_count == 0

        # 3) Another human's message in a log channel -> logged normally.
        human_cached = SimpleNamespace(
            author=SimpleNamespace(id=42, bot=False), content="hello admins", attachments=[]
        )
        await cog.on_raw_message_delete(
            SimpleNamespace(guild_id=100, channel_id=555, message_id=3, cached_message=human_cached)  # type: ignore[arg-type]
        )
        assert record_mock.await_count == 1
        assert record_mock.await_args.kwargs["content"]["content"] == "hello admins"

        # 4) Another bot's message in a log channel -> logged with D4 abbreviation.
        other_bot_cached = SimpleNamespace(
            author=SimpleNamespace(id=888, bot=True), content="X" * 150, attachments=[]
        )
        await cog.on_raw_message_delete(
            SimpleNamespace(
                guild_id=100, channel_id=555, message_id=4, cached_message=other_bot_cached
            )  # type: ignore[arg-type]
        )
        assert record_mock.await_count == 2
        bot_content = record_mock.await_args.kwargs["content"]
        assert bot_content["abbreviated"] is True
        assert len(bot_content["content"]) == 101

    # 5) DB error during is_configured_log_channel must not escape listener.
    with (
        patch.object(
            cog.service,
            "get_settings",
            AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("db down"))),
        ),
        patch.object(cog.service, "record_server_event", AsyncMock()) as rec_after_err,
    ):
        assert await cog.service.is_configured_log_channel(100, 555) is False
        await cog.on_raw_message_delete(
            SimpleNamespace(guild_id=100, channel_id=555, message_id=9, cached_message=own_cached)  # type: ignore[arg-type]
        )
        assert rec_after_err.await_count == 1


@pytest.mark.asyncio
async def test_record_server_event_logs_warning_and_does_not_raise_on_db_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy.exc import OperationalError

    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    guild = SimpleNamespace(id=100)
    settings = CachedLogSettings.defaults()

    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.get_or_create_log_settings",
            AsyncMock(),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.insert_server_log_event",
            AsyncMock(side_effect=OperationalError("INSERT", {}, Exception("db down"))),
        ),
        caplog.at_level("WARNING"),
    ):
        ok = await service.record_server_event(
            guild, LogCategory.MEMBERS, "member_join", subject_id=42
        )

    assert ok is False
    assert any(
        "guild=100" in rec.message
        and "category=members" in rec.message
        and "event_type=member_join" in rec.message
        for rec in caplog.records
    )


def test_bot_channel_perm_errors_requires_attach_files_and_setup_grants_it() -> None:
    from shadow_bot.cogs.logging_cog import _bot_channel_perm_errors

    me = SimpleNamespace(id=999)
    guild = SimpleNamespace(me=me)
    perms_no_attach = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True, attach_files=False
    )
    channel = SimpleNamespace(permissions_for=lambda _member: perms_no_attach)

    missing = _bot_channel_perm_errors(guild, channel, require_embed=True)  # type: ignore[arg-type]
    assert missing == ["Attach Files"]

    # Media channel does not require embed or attach_files.
    missing_media = _bot_channel_perm_errors(
        guild,
        channel,
        require_embed=False,
        require_attach_files=False,  # type: ignore[arg-type]
    )
    assert missing_media == []


@pytest.mark.asyncio
async def test_logging_setup_grants_attach_files_in_bot_overwrite() -> None:
    bot = _make_bot()
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    me = discord.Object(id=999)
    owner = discord.Object(id=1)
    default_role = discord.Object(id=0)
    created_channel = SimpleNamespace(id=777, mention="<#777>")
    captured_overwrites: dict[object, discord.PermissionOverwrite] = {}

    async def _create_text_channel(*, name: str, overwrites: dict, reason: str):
        captured_overwrites.update(overwrites)
        return created_channel

    guild = SimpleNamespace(
        id=100,
        me=me,
        owner=owner,
        default_role=default_role,
        get_role=lambda _rid: None,
        create_text_channel=AsyncMock(side_effect=_create_text_channel),
    )
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=100,
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    fake_settings = SimpleNamespace(enabled_categories=["bot_actions", "members"])
    with (
        patch.object(
            cog, "_require_capability", AsyncMock(return_value=SimpleNamespace(value="owner"))
        ),
        patch("shadow_bot.cogs.logging_cog.permissions_db.list_grants", AsyncMock(return_value=[])),
        patch(
            "shadow_bot.cogs.logging_cog.logging_db.route_enabled_categories_to_channel",
            AsyncMock(return_value=(fake_settings, {})),
        ),
        patch("shadow_bot.cogs.logging_cog.logging_db.record_bot_audit_event", AsyncMock()),
    ):
        await cog.setup_channel.callback(cog, interaction)  # type: ignore[arg-type]

    assert me in captured_overwrites
    assert captured_overwrites[me].attach_files is True
    assert captured_overwrites[me].embed_links is True
    assert captured_overwrites[me].send_messages is True
    assert captured_overwrites[me].view_channel is True


@pytest.mark.asyncio
async def test_send_embed_falls_back_to_chunked_code_blocks_when_upload_rejected() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    channel = MagicMock(spec=discord.TextChannel)

    long_text = "PART1-" + ("A" * 2000) + "-PART2-" + ("B" * 2000) + "-END"
    spec = build_server_event_embed_spec(
        category=LogCategory.MESSAGES,
        event_type="message_delete",
        actor_user_id=None,
        subject_user_id=42,
        channel_id=10,
        details={"message_id": 888},
        content={"content": long_text},
        content_mode=MessageContentMode.CHANNEL,
    )
    assert spec.attachment is not None

    sent_calls: list[tuple[tuple, dict]] = []

    async def _fake_send(*args, **kwargs):
        if "file" in kwargs:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no attach")
        sent_calls.append((args, kwargs))
        return SimpleNamespace(id=5000 + len(sent_calls))

    channel.send = AsyncMock(side_effect=_fake_send)
    bot.get_channel = MagicMock(return_value=channel)

    assert await service._send_embed(555, spec) is True
    # First fallback call sends the embed without a file; subsequent calls send chunked code blocks.
    assert len(sent_calls) >= 3
    assert "embed" in sent_calls[0][1] and "file" not in sent_calls[0][1]
    assert (
        sent_calls[0][1]["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    )

    reconstructed = ""
    for args, kwargs in sent_calls[1:]:
        body = args[0]
        assert body.startswith("```\n") and body.endswith("\n```")
        inner = body[len("```\n") : -len("\n```")]
        assert len(inner) <= 1900
        assert len(body) <= 2000
        assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        reconstructed += inner

    assert long_text in reconstructed


@pytest.mark.asyncio
async def test_record_server_event_does_not_leak_message_content_into_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy.exc import OperationalError

    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    guild = SimpleNamespace(id=100)
    settings = CachedLogSettings(
        enabled_categories=frozenset({"messages"}),
        category_channels={},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )
    secret_text = "TOP_SECRET_USER_MESSAGE_99112233"

    class _FakeOrig(Exception):
        sqlstate = "57P01"

    exc = OperationalError(
        "INSERT INTO server_log_events VALUES (:content)",
        {"content": secret_text},
        _FakeOrig(f"failing row contains ({secret_text})"),
    )

    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.get_or_create_log_settings",
            AsyncMock(),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.insert_server_log_event",
            AsyncMock(side_effect=exc),
        ),
        caplog.at_level("WARNING"),
    ):
        ok = await service.record_server_event(
            guild,
            LogCategory.MESSAGES,
            "message_delete",
            subject_id=42,
            content={"content": secret_text},
        )

    assert ok is False
    assert caplog.records
    full_log = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_text not in full_log
    assert "guild=100" in full_log
    assert "category=messages" in full_log
    assert "event_type=message_delete" in full_log
    assert "OperationalError" in full_log
    assert "57P01" in full_log


@pytest.mark.asyncio
async def test_store_use_refunded_records_failed_audit_event_and_renders() -> None:
    from shadow_bot.db import store as store_db
    from shadow_bot.domain.amounts import CurrencyStyle
    from shadow_bot.domain.history import AuditRow, format_audit_line
    from shadow_bot.domain.logging import category_for_event_type

    assert category_for_event_type("store_use_refunded") is LogCategory.BOT_ACTIONS

    item_id = uuid.uuid4()
    corr_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4())
    session = SimpleNamespace(execute=AsyncMock(), add=MagicMock())
    audit_mock = AsyncMock()

    with (
        patch("shadow_bot.db.store.get_or_create_account", AsyncMock(return_value=account)),
        patch("shadow_bot.db.store.record_bot_audit_event", audit_mock),
    ):
        await store_db.refund_consumed_item(
            session,  # type: ignore[arg-type]
            100,
            42,
            item_id,
            quantity=1,
            item_name="VIP Pass",
            effect_type="grant_role",
            reason="Forbidden: Missing Permissions",
            correlation_id=corr_id,
        )

    audit_mock.assert_awaited_once()
    assert audit_mock.await_args.args[0] is session
    assert audit_mock.await_args.kwargs["event_type"] == "store_use_refunded"
    assert audit_mock.await_args.kwargs["succeeded"] is False
    details = audit_mock.await_args.kwargs["details"]
    assert details["correlation_id"] == str(corr_id)
    assert details["item_name"] == "VIP Pass"
    assert details["effect_type"] == "grant_role"
    assert details["reason"] == "Forbidden: Missing Permissions"

    style = CurrencyStyle(symbol="$", singular="coin", plural="coins")
    line = format_audit_line(
        AuditRow(
            event_type="store_use_refunded",
            succeeded=False,
            details=details,
            created_at=NOW,
            actor_user_id=42,
            subject_user_id=42,
        ),
        style,
    )
    assert "Store item refunded" in line
    assert "VIP Pass" in line
    assert "Missing Permissions" in line


@pytest.mark.asyncio
async def test_record_server_event_recovers_from_fk_violation_and_guild_remove_clears_cache() -> (
    None
):
    from sqlalchemy.exc import IntegrityError

    bot = _make_bot()
    cog = LoggingCog(bot)  # type: ignore[arg-type]
    service = cog.service
    guild = SimpleNamespace(id=100)
    settings = CachedLogSettings.defaults()

    # Simulate stale _ensured_guilds cache after parent row was deleted.
    service._ensured_guilds.add(100)

    class _FkOrig(Exception):
        sqlstate = "23503"

    fk_err = IntegrityError("INSERT", {}, _FkOrig("fk violation"))
    insert_mock = AsyncMock(side_effect=[fk_err, None])
    ensure_mock = AsyncMock()

    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.get_or_create_log_settings",
            ensure_mock,
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.insert_server_log_event",
            insert_mock,
        ),
    ):
        ok = await service.record_server_event(
            guild, LogCategory.MEMBERS, "member_join", subject_id=42
        )

    assert ok is True
    assert ensure_mock.await_count == 1
    assert insert_mock.await_count == 2
    assert 100 in service._ensured_guilds

    # on_guild_remove clears both _ensured_guilds and _cache.
    await cog.on_guild_remove(guild)  # type: ignore[arg-type]
    assert 100 not in service._ensured_guilds
    assert 100 not in service._cache


@pytest.mark.asyncio
async def test_attachment_signed_url_refresh_ignored_and_description_edit_logged() -> None:
    bot = _make_bot(enable_message_content_intent=True)
    guild = SimpleNamespace(id=100)
    bot.get_guild = MagicMock(return_value=guild)
    cog = LoggingCog(bot)  # type: ignore[arg-type]

    cached = SimpleNamespace(
        author=SimpleNamespace(id=42, bot=False),
        content="caption",
        attachments=[
            SimpleNamespace(
                id=55501,
                filename="photo.png",
                description="old alt",
                url="https://cdn.example/photo.png?ex=111&hm=aaa",
            )
        ],
    )
    record_mock = AsyncMock()
    with (
        patch.object(cog.service, "is_configured_log_channel", AsyncMock(return_value=False)),
        patch.object(cog.service, "record_server_event", record_mock),
    ):
        # 1) Signed-URL refresh only (same id, filename, description) -> NOT a change.
        await cog.on_raw_message_edit(
            SimpleNamespace(
                guild_id=100,
                channel_id=200,
                message_id=300,
                cached_message=cached,
                data={
                    "content": "caption",
                    "attachments": [
                        {
                            "id": "55501",
                            "filename": "photo.png",
                            "description": "old alt",
                            "url": "https://cdn.example/photo.png?ex=222&hm=bbb",
                        }
                    ],
                },
            )  # type: ignore[arg-type]
        )
        assert record_mock.await_count == 0

        # 2) Description-only edit -> IS a change.
        await cog.on_raw_message_edit(
            SimpleNamespace(
                guild_id=100,
                channel_id=200,
                message_id=300,
                cached_message=cached,
                data={
                    "content": "caption",
                    "attachments": [
                        {
                            "id": "55501",
                            "filename": "photo.png",
                            "description": "new alt",
                            "url": "https://cdn.example/photo.png?ex=222&hm=bbb",
                        }
                    ],
                },
            )  # type: ignore[arg-type]
        )
        assert record_mock.await_count == 1
        content = record_mock.await_args.kwargs["content"]
        assert "old alt" in content["attachments_before"][0]
        assert "new alt" in content["attachments_after"][0]


@pytest.mark.asyncio
async def test_search_unified_audit_guards_metadata_actor_against_bigint_overflow() -> None:
    from sqlalchemy.dialects import postgresql

    from shadow_bot.db import logging as logging_db

    captured: list[object] = []

    class _ZeroCount:
        def scalar_one(self) -> int:
            return 0

    async def _fake_execute(stmt: object) -> _ZeroCount:
        captured.append(stmt)
        return _ZeroCount()

    fake_session = SimpleNamespace(execute=AsyncMock(side_effect=_fake_execute))
    await logging_db.search_unified_audit(
        fake_session,  # type: ignore[arg-type]
        100,
        category="bot_actions",
        actor_user_id=42,
    )
    compiled = captured[0].compile(  # type: ignore[union-attr]
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql_text = str(compiled)
    assert "^[0-9]{1,19}$" in sql_text
    assert "9223372036854775807" in sql_text


@pytest.mark.asyncio
async def test_get_settings_cache_miss_gets_or_creates_row_even_for_disabled_event() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    guild = SimpleNamespace(id=100)
    default_row = SimpleNamespace(
        enabled_categories=["bot_actions", "members", "moderation"],
        category_channels={},
        message_content_mode="database",
        ignored_channel_ids=[],
        media_log_channel_id=None,
    )
    get_or_create = AsyncMock(return_value=default_row)
    with patch(
        "shadow_bot.services.audit_log.logging_db.get_or_create_log_settings", get_or_create
    ):
        # VOICE is disabled by default, yet the cache-miss read still creates the settings row.
        recorded = await service.record_server_event(guild, LogCategory.VOICE, "voice_join")

    assert recorded is False
    get_or_create.assert_awaited_once()
    assert 100 in service._ensured_guilds


async def test_record_server_event_uses_committed_mode_over_stale_cache() -> None:
    """Regression (D2): a stale cached ``database`` mode must not store text once the
    committed mode is ``channel``; the channel post then carries the content."""
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    service._ensured_guilds.add(100)
    stale = CachedLogSettings(
        enabled_categories=frozenset({"messages"}),
        category_channels={"messages": 555},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )
    payload = {"content": "secret deleted text"}
    insert_mock = AsyncMock()
    send_mock = AsyncMock(return_value=True)
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=stale)),
        patch.object(service, "_send_embed", send_mock),
        patch(
            "shadow_bot.services.audit_log.logging_db.read_content_mode_for_insert",
            AsyncMock(return_value=MessageContentMode.CHANNEL),
        ),
        patch("shadow_bot.services.audit_log.logging_db.insert_server_log_event", insert_mock),
    ):
        assert await service.record_server_event(
            SimpleNamespace(id=100),
            LogCategory.MESSAGES,
            "message_delete",
            channel_id=1,
            content=payload,
        )
    assert insert_mock.await_args.kwargs["content"] is None
    send_mock.assert_awaited_once()
    spec = send_mock.await_args.args[1]
    rendered = " ".join([spec.description or ""] + [str(v) for _, v, _ in spec.fields])
    assert "secret deleted text" in rendered


async def test_outbox_skips_event_whose_lease_was_reclaimed() -> None:
    """Regression: an expired lease reclaimed by another worker is not sent or marked."""
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    fake_event = SimpleNamespace(
        id=uuid.uuid4(),
        guild_id=100,
        event_type="logging_config_changed",
        succeeded=True,
        details={"setting": "mode", "old": "a", "new": "b"},
        created_at=NOW,
        outbox_claimed_until=NOW,
    )
    settings = CachedLogSettings(
        enabled_categories=frozenset({"bot_actions"}),
        category_channels={"bot_actions": 555},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )
    send_mock = AsyncMock(return_value=True)
    mark_mock = AsyncMock(return_value=1)
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch.object(service, "_send_embed", send_mock),
        patch(
            "shadow_bot.services.audit_log.economy_db.get_settings",
            AsyncMock(return_value=None),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.claim_unposted_audit_events",
            AsyncMock(return_value=[(fake_event, 1, None)]),
        ),
        patch(
            "shadow_bot.services.audit_log.logging_db.renew_audit_event_lease",
            AsyncMock(return_value=None),
        ),
        patch("shadow_bot.services.audit_log.logging_db.mark_audit_events_posted", mark_mock),
    ):
        assert await service.flush_outbox_batch() == 0
    send_mock.assert_not_awaited()
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "event_type"),
    [
        (LogCategory.MEMBERS, "member_join"),
        (LogCategory.VOICE, "voice_join"),
    ],
)
async def test_record_server_event_skips_content_mode_query_when_content_is_none(
    category: LogCategory,
    event_type: str,
) -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    service._ensured_guilds.add(100)
    settings = CachedLogSettings(
        enabled_categories=frozenset({"members", "voice"}),
        category_channels={},
        message_content_mode=MessageContentMode.DATABASE,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )
    read_mode = AsyncMock(return_value=MessageContentMode.CHANNEL)
    insert_mock = AsyncMock()
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.read_content_mode_for_insert",
            read_mode,
        ),
        patch("shadow_bot.services.audit_log.logging_db.insert_server_log_event", insert_mock),
    ):
        ok = await service.record_server_event(
            SimpleNamespace(id=100),
            category,
            event_type,
            subject_id=42,
            content=None,
        )

    assert ok is True
    read_mode.assert_not_awaited()
    insert_mock.assert_awaited_once()
    assert insert_mock.await_args.kwargs["content"] is None


@pytest.mark.asyncio
async def test_record_server_event_reads_committed_mode_when_content_present() -> None:
    bot = _make_bot()
    service = AuditLogService(bot)  # type: ignore[arg-type]
    service._ensured_guilds.add(100)
    settings = CachedLogSettings(
        enabled_categories=frozenset({"messages"}),
        category_channels={},
        message_content_mode=MessageContentMode.CHANNEL,
        ignored_channel_ids=frozenset(),
        media_log_channel_id=None,
    )
    payload = {"content": "hello world"}
    read_mode = AsyncMock(return_value=MessageContentMode.DATABASE)
    insert_mock = AsyncMock()
    with (
        patch.object(service, "get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.services.audit_log.logging_db.read_content_mode_for_insert",
            read_mode,
        ),
        patch("shadow_bot.services.audit_log.logging_db.insert_server_log_event", insert_mock),
    ):
        ok = await service.record_server_event(
            SimpleNamespace(id=100),
            LogCategory.MESSAGES,
            "message_delete",
            subject_id=42,
            channel_id=1,
            content=payload,
        )

    assert ok is True
    read_mode.assert_awaited_once()
    insert_mock.assert_awaited_once()
    assert insert_mock.await_args.kwargs["content"] == payload
