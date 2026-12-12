"""Private support ticketing commands (`/tickets`, `/ticket`), persistent UI, and recovery loop."""

from __future__ import annotations

import contextlib
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy.exc import IntegrityError

from shadow_bot.cogs._permissions import member_role_ids, resolve_capability
from shadow_bot.db import logging as logging_db
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.models import TicketSettings, TicketType
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.logging import truncate_text
from shadow_bot.domain.permissions import CAPABILITY_LABELS, Capability
from shadow_bot.domain.tickets import (
    CLOSE_REASON_MAX_LENGTH,
    DEFAULT_SETUP_CATEGORY_NAME,
    DEFAULT_SETUP_TRANSCRIPT_CHANNEL_NAME,
    DEFAULT_STARTER_TYPE_DESCRIPTION,
    DEFAULT_STARTER_TYPE_KEY,
    DEFAULT_STARTER_TYPE_LABEL,
    PANEL_MAX_BUTTONS,
    PANEL_MAX_SELECT_OPTIONS,
    PANEL_MAX_SELECTS_PER_MESSAGE,
    RECOVERY_INTERVAL_MINUTES,
    RULE_NAMES,
    TicketStatus,
    TicketValidationError,
    can_close_ticket,
    format_panel_description,
    parse_rule_value,
    resolve_rules,
    validate_type_description,
    validate_type_key,
    validate_type_label,
)
from shadow_bot.services.tickets import (
    TicketService,
    bot_category_perm_errors,
    unmentionable_manage_roles,
    validate_transcript_channel,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

RULE_CHOICES = [app_commands.Choice(name=name, value=name) for name in RULE_NAMES]

ROLE_TARGET_CHOICES = [
    app_commands.Choice(name="open (who can open tickets)", value="open"),
    app_commands.Choice(name="manage (who can view, answer, and close)", value="manage"),
]

ROLE_ACTION_CHOICES = [
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove"),
    app_commands.Choice(name="clear", value="clear"),
]


# --- Persistent DynamicItem UI (survives restarts) ---------------------------


_UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class TicketOpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"^ticket:open:(?P<type_id>{_UUID_PATTERN})$",
):
    """Persistent button on the 'Open a ticket' panel."""

    def __init__(
        self,
        type_id: uuid.UUID,
        *,
        label: str = "Open ticket",
        emoji: str | None = None,
    ) -> None:
        button_kwargs: dict[str, Any] = {
            "label": truncate_text(label, 80),
            "style": discord.ButtonStyle.primary,
            "custom_id": f"ticket:open:{type_id}",
        }
        if emoji:
            button_kwargs["emoji"] = emoji
        try:
            button = discord.ui.Button(**button_kwargs)
        except ValueError:
            button_kwargs.pop("emoji", None)
            button = discord.ui.Button(**button_kwargs)
        super().__init__(button)
        self.type_id = type_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> TicketOpenButton:
        return cls(uuid.UUID(match["type_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("TicketsCog")
        if not isinstance(cog, TicketsCog):
            await interaction.response.send_message(
                "Ticketing is unavailable right now.", ephemeral=True
            )
            return
        await cog.handle_panel_open(interaction, self.type_id)


class TicketOpenSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"^ticket:select:(?P<guild_id>\d+)(?::(?P<page>\d+))?$",
):
    """Persistent select menu on the 'Open a ticket' panel when >5 types are enabled."""

    def __init__(
        self,
        guild_id: int,
        options: list[discord.SelectOption] | None = None,
        *,
        page: int | None = None,
        placeholder: str | None = None,
    ) -> None:
        custom_id = (
            f"ticket:select:{guild_id}" if page is None else f"ticket:select:{guild_id}:{page}"
        )
        select = discord.ui.Select(
            placeholder=placeholder or "Choose a ticket type to open…",
            min_values=1,
            max_values=1,
            options=options or [discord.SelectOption(label="Loading…", value="0")],
            custom_id=custom_id,
        )
        super().__init__(select)
        self.guild_id = guild_id
        self.page = page

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Select,
        match: re.Match[str],
        /,
    ) -> TicketOpenSelect:
        raw_page = match.groupdict().get("page")
        page = int(raw_page) if raw_page is not None else None
        instance = cls(int(match["guild_id"]), page=page)
        instance._item = item
        return instance

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                "This ticket panel belongs to a different server.", ephemeral=True
            )
            return
        cog = interaction.client.get_cog("TicketsCog")
        if not isinstance(cog, TicketsCog):
            await interaction.response.send_message(
                "Ticketing is unavailable right now.", ephemeral=True
            )
            return
        values = self.item.values
        if not values:
            await interaction.response.send_message("No ticket type selected.", ephemeral=True)
            return
        try:
            type_id = uuid.UUID(values[0])
        except ValueError:
            await interaction.response.send_message(
                "Invalid ticket type selection.", ephemeral=True
            )
            return
        await cog.handle_panel_open(interaction, type_id)


class TicketCloseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"^ticket:close:(?P<ticket_id>{_UUID_PATTERN})$",
):
    """Persistent Close button on a ticket's welcome message."""

    def __init__(self, ticket_id: uuid.UUID) -> None:
        super().__init__(
            discord.ui.Button(
                label="Close Ticket",
                style=discord.ButtonStyle.danger,
                custom_id=f"ticket:close:{ticket_id}",
            )
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> TicketCloseButton:
        return cls(uuid.UUID(match["ticket_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("TicketsCog")
        if not isinstance(cog, TicketsCog):
            await interaction.response.send_message(
                "Ticketing is unavailable right now.", ephemeral=True
            )
            return
        await cog.handle_close_button(interaction, self.ticket_id)


class TicketWelcomeView(discord.ui.View):
    """Persistent view attached to a ticket's welcome message."""

    def __init__(self, ticket_id: uuid.UUID) -> None:
        super().__init__(timeout=None)
        self.add_item(TicketCloseButton(ticket_id))


class TicketPanelView(discord.ui.View):
    """Persistent view attached to the 'Open a ticket' panel."""

    def __init__(
        self,
        guild_id: int,
        enabled_types: list[TicketType],
        *,
        page_offset: int = 0,
    ) -> None:
        super().__init__(timeout=None)
        if len(enabled_types) <= PANEL_MAX_BUTTONS and page_offset == 0:
            for tt in enabled_types:
                self.add_item(TicketOpenButton(tt.id, label=tt.label, emoji=tt.emoji))
        else:
            chunks = [
                enabled_types[i : i + PANEL_MAX_SELECT_OPTIONS]
                for i in range(0, len(enabled_types), PANEL_MAX_SELECT_OPTIONS)
            ][:PANEL_MAX_SELECTS_PER_MESSAGE]
            multi = len(chunks) > 1 or page_offset > 0
            for idx, chunk in enumerate(chunks):
                options: list[discord.SelectOption] = []
                for tt in chunk:
                    opt_kwargs: dict[str, Any] = {
                        "label": truncate_text(tt.label, 100),
                        "value": str(tt.id),
                    }
                    if tt.description:
                        opt_kwargs["description"] = truncate_text(tt.description, 100)
                    if tt.emoji:
                        opt_kwargs["emoji"] = tt.emoji
                    try:
                        options.append(discord.SelectOption(**opt_kwargs))
                    except ValueError:
                        opt_kwargs.pop("emoji", None)
                        options.append(discord.SelectOption(**opt_kwargs))
                page_num = page_offset + idx
                start_n = page_num * PANEL_MAX_SELECT_OPTIONS + 1
                end_n = start_n + len(chunk) - 1
                placeholder = (
                    f"Choose a ticket type ({start_n}–{end_n})…"
                    if multi
                    else "Choose a ticket type to open…"
                )
                self.add_item(
                    TicketOpenSelect(
                        guild_id,
                        options,
                        page=page_num if multi else None,
                        placeholder=placeholder,
                    )
                )


class CloseReasonModal(discord.ui.Modal, title="Close Ticket"):
    """Modal used to collect a required close reason (and confirm close)."""

    reason = discord.ui.TextInput(
        label="Close reason",
        placeholder="Briefly explain why this ticket is being closed…",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=CLOSE_REASON_MAX_LENGTH,
    )

    def __init__(self, cog: TicketsCog, ticket_id: uuid.UUID) -> None:
        super().__init__()
        self._cog = cog
        self._ticket_id = ticket_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._cog._execute_close(interaction, self._ticket_id, reason=str(self.reason.value))


class ConfirmCloseView(discord.ui.View):
    """Ephemeral confirmation step for the Close button."""

    def __init__(self, cog: TicketsCog, ticket_id: uuid.UUID, actor_id: int) -> None:
        super().__init__(timeout=60)
        self._cog = cog
        self._ticket_id = ticket_id
        self._actor_id = actor_id

    @discord.ui.button(label="Confirm Close", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseView]
    ) -> None:
        if interaction.user.id != self._actor_id:
            await interaction.response.send_message(
                "Only the member who clicked Close can confirm this.", ephemeral=True
            )
            return
        self.stop()
        await self._cog._execute_close(interaction, self._ticket_id, reason=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseView]
    ) -> None:
        if interaction.user.id != self._actor_id:
            await interaction.response.send_message(
                "Only the member who clicked Close can cancel this.", ephemeral=True
            )
            return
        self.stop()
        await interaction.response.edit_message(content="Ticket close cancelled.", view=None)


# --- Helper formatters -------------------------------------------------------


def _format_role_list(role_ids: list[int], *, empty_label: str) -> str:
    if not role_ids:
        return empty_label
    return ", ".join(f"<@&{rid}>" for rid in role_ids)


def _format_rule_display(rule: str, value: Any) -> str:
    if rule == "max_open_per_user":
        return "unlimited (0)" if value == 0 else str(value)
    if rule == "inactivity_close_hours":
        return "off" if not value else f"{value} hour(s)"
    if rule == "transcript_channel_id":
        return f"<#{value}>" if value else "not set"
    if rule == "welcome_message":
        return truncate_text(str(value), 200) if value else "(built-in default)"
    if isinstance(value, bool):
        return "enabled" if value else "disabled"
    return str(value)


def _build_panel_embed(
    enabled_types: list[TicketType], *, page_suffix: str | None = None
) -> discord.Embed:
    entries = [(tt.emoji, tt.label, tt.description) for tt in enabled_types]
    title = f"Open a Support Ticket ({page_suffix})" if page_suffix else "Open a Support Ticket"
    embed = discord.Embed(
        title=title,
        description=format_panel_description(entries),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Only you and the relevant support team will see your ticket.")
    return embed


# --- TicketsCog --------------------------------------------------------------


class TicketsCog(commands.Cog):
    """Per-guild ticketing configuration (`/tickets`) and ticket actions (`/ticket`)."""

    tickets_group = app_commands.Group(
        name="tickets",
        description="Configure server ticketing types, rules, transcripts, and panels",
        guild_only=True,
    )
    type_group = app_commands.Group(
        name="type",
        description="Create, edit, delete, and configure ticket types",
        parent=tickets_group,
    )
    rules_group = app_commands.Group(
        name="rules",
        description="View or update server-wide and per-type ticket rules",
        parent=tickets_group,
    )

    ticket_group = app_commands.Group(
        name="ticket",
        description="Open, close, or manage members in a support ticket",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot
        self.service: TicketService = getattr(bot, "tickets", None) or TicketService(bot)

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(TicketOpenButton, TicketOpenSelect, TicketCloseButton)
        self.recovery_loop.start()

    async def cog_unload(self) -> None:
        self.recovery_loop.cancel()

    # --- Authorization helpers -----------------------------------------------

    async def _require_manage_tickets(self, interaction: discord.Interaction) -> Authority | None:
        standing, _grant = await resolve_capability(
            self.bot, interaction, Capability.MANAGE_TICKETS
        )
        if standing is Authority.NONE:
            await interaction.response.send_message(
                f"You need the **{CAPABILITY_LABELS[Capability.MANAGE_TICKETS]}** capability "
                "(or be the server owner) for this command.",
                ephemeral=True,
            )
            return None
        return standing

    # --- Autocompletes -------------------------------------------------------

    async def _type_key_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        needle = current.strip().lower()
        async with self.bot.database.sessions() as session:
            types = await tickets_db.list_ticket_types(session, interaction.guild_id)
        return [
            app_commands.Choice(name=f"{tt.label} ({tt.key})", value=tt.key)
            for tt in types
            if not needle or needle in tt.key.lower() or needle in tt.label.lower()
        ][:25]

    async def _enabled_type_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        needle = current.strip().lower()
        async with self.bot.database.sessions() as session:
            types = await tickets_db.list_ticket_types(
                session, interaction.guild_id, enabled_only=True
            )
        return [
            app_commands.Choice(name=f"{tt.label} ({tt.key})", value=tt.key)
            for tt in types
            if not needle or needle in tt.key.lower() or needle in tt.label.lower()
        ][:25]

    # --- Shared button / modal handlers --------------------------------------

    async def handle_panel_open(self, interaction: discord.Interaction, type_id: uuid.UUID) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Tickets can only be opened inside a server.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        result = await self.service.open_ticket(
            interaction.guild,
            interaction.user,
            type_id,
            close_view_factory=TicketWelcomeView,
        )
        await interaction.followup.send(
            result.message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_close_button(
        self, interaction: discord.Interaction, ticket_id: uuid.UUID
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This button only works inside a server.", ephemeral=True
            )
            return

        async with self.bot.database.sessions() as session:
            ticket = await tickets_db.get_ticket(session, ticket_id)
            if ticket is None or ticket.guild_id != interaction.guild.id:
                await interaction.response.send_message("Ticket not found.", ephemeral=True)
                return
            if interaction.channel_id != ticket.channel_id:
                await interaction.response.send_message(
                    "This close button can only be used inside its ticket channel.",
                    ephemeral=True,
                )
                return
            if ticket.status != TicketStatus.OPEN.value:
                await interaction.response.send_message(
                    "This ticket is already being closed or is already closed.", ephemeral=True
                )
                return
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            settings = await tickets_db.get_ticket_settings(session, interaction.guild.id)
            if ticket_type is None:
                await interaction.response.send_message("Ticket type not found.", ephemeral=True)
                return
            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )

        is_owner = (
            interaction.guild.owner_id is not None
            and interaction.user.id == interaction.guild.owner_id
        )
        if not can_close_ticket(
            interaction.user.id,
            member_role_ids(interaction.user),
            opener_user_id=ticket.opener_user_id,
            manage_role_ids=ticket_type.manage_role_ids,
            opener_can_close=rules.opener_can_close,
            is_guild_owner=is_owner,
        ):
            await interaction.response.send_message(
                "You do not have permission to close this ticket.", ephemeral=True
            )
            return

        if rules.require_close_reason:
            await interaction.response.send_modal(CloseReasonModal(self, ticket_id))
            return

        view = ConfirmCloseView(self, ticket_id, interaction.user.id)
        await interaction.response.send_message(
            "Are you sure you want to close this ticket? Its transcript will be saved and this "
            "channel will be deleted.",
            view=view,
            ephemeral=True,
        )

    async def _execute_close(
        self,
        interaction: discord.Interaction,
        ticket_id: uuid.UUID,
        *,
        reason: str | None,
    ) -> None:
        if interaction.guild is None:
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        is_owner = (
            interaction.guild.owner_id is not None
            and interaction.user.id == interaction.guild.owner_id
        )
        result = await self.service.close_ticket(
            interaction.guild,
            ticket_id,
            actor_user_id=interaction.user.id,
            actor_role_ids=member_role_ids(interaction.user),
            is_guild_owner=is_owner,
            reason=reason,
        )
        # If the ticket channel was just deleted, followup may 404 — swallow cleanly.
        with contextlib.suppress(discord.NotFound):
            await interaction.followup.send(
                result.message,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    # --- /tickets setup ------------------------------------------------------

    @tickets_group.command(
        name="setup",
        description="Create Tickets category, private transcript channel, and starter help type",
    )
    async def tickets_setup(self, interaction: discord.Interaction) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild is not None
        guild = interaction.guild

        missing = bot_category_perm_errors(guild, None)
        if missing:
            await interaction.response.send_message(
                f"I need **{', '.join(missing)}** in this server to run `/tickets setup`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Find roles holding manage_tickets so they can see ticket-transcripts (Q6).
        async with self.bot.database.sessions() as session:
            grants = await permissions_db.list_grants(session, guild.id)
        manager_role_ids = [
            g.role_id for g in grants if g.capability == Capability.MANAGE_TICKETS.value
        ]

        try:
            category = await guild.create_category(
                DEFAULT_SETUP_CATEGORY_NAME,
                reason=f"Ticketing setup by {interaction.user} ({interaction.user.id})",
            )
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Could not create the `{DEFAULT_SETUP_CATEGORY_NAME}` category "
                f"({type(exc).__name__}).",
                ephemeral=True,
            )
            return

        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
        }
        if guild.me is not None:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                read_message_history=True,
            )
        for rid in manager_role_ids:
            role = guild.get_role(rid)
            if role is not None:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, read_message_history=True
                )

        try:
            transcript_channel = await guild.create_text_channel(
                DEFAULT_SETUP_TRANSCRIPT_CHANNEL_NAME,
                category=category,
                overwrites=overwrites,
                reason=f"Ticketing setup by {interaction.user} ({interaction.user.id})",
            )
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Created category **{category.name}**, but could not create "
                f"`#{DEFAULT_SETUP_TRANSCRIPT_CHANNEL_NAME}` ({type(exc).__name__}).",
                ephemeral=True,
            )
            return

        created_starter = False
        async with self.bot.database.sessions.begin() as session:
            _settings, old_tr = await tickets_db.set_server_rule(
                session, guild.id, "transcript_channel_id", transcript_channel.id
            )
            await tickets_db.set_setup_transcript_channel(session, guild.id, transcript_channel.id)
            existing_help = await tickets_db.get_ticket_type_by_key(
                session, guild.id, DEFAULT_STARTER_TYPE_KEY
            )
            if existing_help is None:
                await tickets_db.create_ticket_type(
                    session,
                    guild.id,
                    key=DEFAULT_STARTER_TYPE_KEY,
                    label=DEFAULT_STARTER_TYPE_LABEL,
                    description=DEFAULT_STARTER_TYPE_DESCRIPTION,
                    parent_category_id=category.id,
                    manage_role_ids=[],
                    enabled=False,
                )
                created_starter = True
            await logging_db.record_bot_audit_event(
                session,
                guild.id,
                event_type="ticket_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": "setup",
                    "old": {"transcript_channel_id": old_tr},
                    "new": {
                        "category_id": category.id,
                        "transcript_channel_id": transcript_channel.id,
                        "starter_type_created": created_starter,
                    },
                },
            )

        starter_note = (
            f"• Starter type **`{DEFAULT_STARTER_TYPE_KEY}`** created (disabled until manage "
            "roles are added).\n"
            if created_starter
            else f"• Existing **`{DEFAULT_STARTER_TYPE_KEY}`** type left unchanged.\n"
        )
        intent_warn = (
            "\n⚠️ **Warning:** The message-content intent is currently disabled "
            "(`ENABLE_MESSAGE_CONTENT_INTENT=false`). Ticket closes still work, but saved "
            "transcripts will note that message content is unavailable.\n"
            if getattr(getattr(self.bot, "settings", None), "enable_message_content_intent", True)
            is False
            else ""
        )
        await interaction.followup.send(
            f"Ticketing setup complete!\n"
            f"• Category: **{category.name}**\n"
            f"• Transcript channel: {transcript_channel.mention} (private to owner & "
            "`manage_tickets` roles)\n"
            f"{starter_note}"
            f"{intent_warn}\n"
            "**Next steps:**\n"
            "1. Add at least one manage role: `/tickets type roles help manage add @role`\n"
            "2. Enable the type: `/tickets type edit help enabled:True`\n"
            "3. Post the panel: `/tickets panel #channel`",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # --- /tickets type ... ---------------------------------------------------

    @type_group.command(name="create", description="Create a new ticket type")
    @app_commands.describe(
        key="Short slug (2–20 lowercase letters, digits, or hyphens; used in channel names)",
        label="Display name shown on buttons and embeds",
        emoji="Optional emoji for the panel button or select option",
        description="Optional short description shown on the panel",
    )
    async def type_create(
        self,
        interaction: discord.Interaction,
        key: str,
        label: str,
        emoji: str | None = None,
        description: str | None = None,
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        try:
            clean_key = validate_type_key(key)
            clean_label = validate_type_label(label)
            clean_desc = validate_type_description(description)
        except TicketValidationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        clean_emoji = (emoji or "").strip()[:64] or None

        try:
            async with self.bot.database.sessions.begin() as session:
                existing_types = await tickets_db.list_ticket_types(session, interaction.guild_id)
                default_cat = next(
                    (t.parent_category_id for t in existing_types if t.parent_category_id), None
                )
                await tickets_db.create_ticket_type(
                    session,
                    interaction.guild_id,
                    key=clean_key,
                    label=clean_label,
                    emoji=clean_emoji,
                    description=clean_desc,
                    parent_category_id=default_cat,
                    enabled=False,
                )
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="ticket_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": f"type:{clean_key}",
                        "old": None,
                        "new": {"label": clean_label, "emoji": clean_emoji, "enabled": False},
                    },
                )
        except IntegrityError:
            await interaction.response.send_message(
                f"A ticket type with key `{clean_key}` already exists in this server.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"Created ticket type **`{clean_key}`** ({clean_label}).\n"
            f"Add manage roles with `/tickets type roles {clean_key} manage add @role`, "
            f"then enable it with `/tickets type edit {clean_key} enabled:True`.",
            ephemeral=True,
        )

    @type_group.command(name="edit", description="Edit an existing ticket type")
    @app_commands.autocomplete(key=_type_key_autocomplete)
    @app_commands.describe(
        key="Ticket type key",
        label="New display label",
        emoji="New emoji (use `none` to clear)",
        description="New description",
        enabled="Enable or disable this ticket type",
    )
    async def type_edit(
        self,
        interaction: discord.Interaction,
        key: str,
        label: str | None = None,
        emoji: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        if label is None and emoji is None and description is None and enabled is None:
            await interaction.response.send_message(
                "Provide at least one field to update.", ephemeral=True
            )
            return

        clean_key = key.strip().lower()
        try:
            new_label = validate_type_label(label) if label is not None else None
            new_desc = validate_type_description(description) if description is not None else None
        except TicketValidationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        async with self.bot.database.sessions.begin() as session:
            row = await tickets_db.get_ticket_type_by_key(
                session, interaction.guild_id, clean_key, lock=True
            )
            if row is None:
                await interaction.response.send_message(
                    f"Ticket type `{clean_key}` not found.", ephemeral=True
                )
                return

            if enabled is True and not row.manage_role_ids:
                await interaction.response.send_message(
                    f"Cannot enable `{clean_key}` until it has at least one manage role. "
                    f"Run `/tickets type roles {clean_key} manage add @role` first.",
                    ephemeral=True,
                )
                return

            changes_old: dict[str, Any] = {}
            changes_new: dict[str, Any] = {}

            if new_label is not None and new_label != row.label:
                changes_old["label"] = row.label
                changes_new["label"] = new_label
                row.label = new_label
            if emoji is not None:
                parsed_emoji = (
                    None if emoji.strip().lower() in {"none", "clear", ""} else emoji.strip()[:64]
                )
                if parsed_emoji != row.emoji:
                    changes_old["emoji"] = row.emoji
                    changes_new["emoji"] = parsed_emoji
                    row.emoji = parsed_emoji
            if new_desc is not None and new_desc != row.description:
                changes_old["description"] = row.description
                changes_new["description"] = new_desc
                row.description = new_desc
            if enabled is not None and enabled != row.enabled:
                changes_old["enabled"] = row.enabled
                changes_new["enabled"] = enabled
                row.enabled = enabled

            if changes_new:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="ticket_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": f"type:{clean_key}",
                        "old": changes_old,
                        "new": changes_new,
                    },
                )

        if not changes_new:
            await interaction.response.send_message("No changes were needed.", ephemeral=True)
            return

        summary = ", ".join(f"`{k}` → `{v}`" for k, v in changes_new.items())
        await interaction.response.send_message(
            f"Updated ticket type **`{clean_key}`**: {summary}.", ephemeral=True
        )

    @type_group.command(
        name="delete", description="Delete a ticket type (refused if open tickets exist)"
    )
    @app_commands.autocomplete(key=_type_key_autocomplete)
    async def type_delete(self, interaction: discord.Interaction, key: str) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None
        clean_key = key.strip().lower()

        async with self.bot.database.sessions.begin() as session:
            ok, message = await tickets_db.delete_ticket_type(
                session, interaction.guild_id, clean_key
            )
            if ok:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="ticket_config_changed",
                    actor_user_id=interaction.user.id,
                    details={"setting": f"type:{clean_key}", "old": "exists", "new": "deleted"},
                )

        await interaction.response.send_message(message, ephemeral=True)

    @type_group.command(name="list", description="List all ticket types configured for this server")
    async def type_list(self, interaction: discord.Interaction) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions() as session:
            types = await tickets_db.list_ticket_types(session, interaction.guild_id)

        if not types:
            await interaction.response.send_message(
                "No ticket types configured yet. Run `/tickets setup` or `/tickets type create`.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(title="Ticket Types", color=discord.Color.blurple())
        for tt in types[:25]:
            status = "Enabled" if tt.enabled else "Disabled"
            prefix = f"{tt.emoji} " if tt.emoji else ""
            cat_text = f"<#{tt.parent_category_id}>" if tt.parent_category_id else "None"
            open_roles_text = _format_role_list(tt.open_role_ids, empty_label="@everyone")
            manage_roles_text = _format_role_list(tt.manage_role_ids, empty_label="*(none)*")
            val = (
                f"**Status:** {status} · **Tickets opened:** {tt.next_number}\n"
                f"**Open roles:** {open_roles_text}\n"
                f"**Manage roles:** {manage_roles_text}\n"
                f"**Category:** {cat_text}"
            )
            if tt.description:
                val = f"{tt.description}\n{val}"
            embed.add_field(
                name=f"{prefix}{tt.label} (`{tt.key}`)",
                value=truncate_text(val, 1024),
                inline=False,
            )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @type_group.command(
        name="roles", description="Add, remove, or clear open/manage roles on a type"
    )
    @app_commands.autocomplete(key=_type_key_autocomplete)
    @app_commands.choices(which=ROLE_TARGET_CHOICES, action=ROLE_ACTION_CHOICES)
    @app_commands.describe(
        key="Ticket type key",
        which="Whether to modify open roles or manage roles",
        action="add, remove, or clear",
        role="The role to add or remove (omit for clear)",
    )
    async def type_roles(
        self,
        interaction: discord.Interaction,
        key: str,
        which: app_commands.Choice[str],
        action: app_commands.Choice[str],
        role: discord.Role | None = None,
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        clean_key = key.strip().lower()
        target = which.value
        act = action.value

        if act in {"add", "remove"} and role is None:
            await interaction.response.send_message(
                f"Provide a `role` when using `{act}`.", ephemeral=True
            )
            return
        if role is not None and role.is_default():
            if target == "manage":
                await interaction.response.send_message(
                    "`@everyone` cannot be a manage role.", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "To allow `@everyone` to open this type, use `clear` on `open` roles.",
                    ephemeral=True,
                )
            return

        async with self.bot.database.sessions.begin() as session:
            row, old_ids, new_ids, auto_disabled = await tickets_db.update_type_roles(
                session,
                interaction.guild_id,
                clean_key,
                target=target,
                action=act,
                role_id=role.id if role is not None else None,
            )
            if row is None:
                await interaction.response.send_message(
                    f"Ticket type `{clean_key}` not found.", ephemeral=True
                )
                return
            if old_ids != new_ids:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="ticket_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": f"type:{clean_key}:{target}_role_ids",
                        "old": old_ids,
                        "new": new_ids,
                    },
                )

        empty_label = "@everyone" if target == "open" else "*(none)*"
        notes: list[str] = []
        if auto_disabled:
            notes.append(
                "This type was automatically **disabled** because it now has no manage roles."
            )

        deferred = False
        if target == "manage" and old_ids != new_ids and interaction.guild is not None:
            await interaction.response.defer(ephemeral=True)
            deferred = True
            updated_count, failed_count = await self.service.reconcile_type_tickets(
                interaction.guild,
                row.id,
            )
            if updated_count or failed_count:
                notes.append(
                    f"Reconciled open tickets: **{updated_count}** updated, "
                    f"**{failed_count}** failed"
                    + (" (failures will retry automatically)." if failed_count else ".")
                )

        if (
            target == "manage"
            and act == "add"
            and role is not None
            and interaction.guild is not None
        ):
            unmentionable = unmentionable_manage_roles(interaction.guild, [role.id])
            if unmentionable:
                notes.append(
                    f"⚠️ Warning: {role.mention} is not mentionable and I lack "
                    "**Mention Everyone**, so welcome pings will not notify its members."
                )

        extra = ("\n" + "\n".join(notes)) if notes else ""
        reply_text = (
            f"Updated **{target}** roles for **`{clean_key}`**: "
            f"{_format_role_list(new_ids, empty_label=empty_label)}{extra}"
        )
        if deferred:
            await interaction.followup.send(
                reply_text,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.send_message(
                reply_text,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @type_group.command(name="category", description="Set the Discord category for a ticket type")
    @app_commands.autocomplete(key=_type_key_autocomplete)
    async def type_category(
        self,
        interaction: discord.Interaction,
        key: str,
        category: discord.CategoryChannel,
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild is not None
        clean_key = key.strip().lower()

        async with self.bot.database.sessions.begin() as session:
            row, old_cat = await tickets_db.set_type_category(
                session, interaction.guild.id, clean_key, category.id
            )
            if row is None:
                await interaction.response.send_message(
                    f"Ticket type `{clean_key}` not found.", ephemeral=True
                )
                return
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild.id,
                event_type="ticket_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": f"type:{clean_key}:parent_category_id",
                    "old": old_cat,
                    "new": category.id,
                },
            )

        missing = bot_category_perm_errors(interaction.guild, category)
        warn = (
            f"\nWarning: I am currently missing **{', '.join(missing)}** in **{category.name}**."
            if missing
            else ""
        )
        await interaction.response.send_message(
            f"Set category for **`{clean_key}`** to **{category.name}**.{warn}",
            ephemeral=True,
        )

    # --- /tickets rules set|show ---------------------------------------------

    @rules_group.command(
        name="set",
        description="Set a server default rule or per-type override (use `inherit` to clear)",
    )
    @app_commands.choices(rule=RULE_CHOICES)
    @app_commands.autocomplete(type_key=_type_key_autocomplete)
    @app_commands.describe(
        rule="Rule to configure",
        value="New value (or `inherit` when overriding a type to clear the override)",
        type_key="Optional ticket type key (omit to change server-wide default)",
    )
    async def rules_set(
        self,
        interaction: discord.Interaction,
        rule: app_commands.Choice[str],
        value: str,
        type_key: str | None = None,
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        rule_name = rule.value
        is_override = type_key is not None
        try:
            parsed = parse_rule_value(rule_name, value, is_override=is_override)
        except TicketValidationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if rule_name == "transcript_channel_id" and parsed is not None:
            assert interaction.guild is not None
            tr_channel, _ = await self.service._resolve_text_channel(interaction.guild, parsed)
            is_ticket_ch = self.service.is_ticket_channel(parsed)
            if not is_ticket_ch:
                async with self.bot.database.sessions() as session:
                    is_ticket_ch = (
                        await tickets_db.get_ticket_by_channel(session, parsed) is not None
                    )
            tr_error = validate_transcript_channel(
                interaction.guild, tr_channel, is_ticket_channel=is_ticket_ch
            )
            if tr_error is not None:
                await interaction.response.send_message(tr_error, ephemeral=True)
                return

        if type_key is None:
            async with self.bot.database.sessions.begin() as session:
                _settings, old_val = await tickets_db.set_server_rule(
                    session, interaction.guild_id, rule_name, parsed
                )
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="ticket_config_changed",
                    actor_user_id=interaction.user.id,
                    details={"setting": f"default:{rule_name}", "old": old_val, "new": parsed},
                )
            display = _format_rule_display(rule_name, parsed)
            await interaction.response.send_message(
                f"Updated server default **`{rule_name}`** → {display}.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        clean_key = type_key.strip().lower()
        async with self.bot.database.sessions.begin() as session:
            row, old_val = await tickets_db.set_type_rule(
                session, interaction.guild_id, clean_key, rule_name, parsed
            )
            if row is None:
                await interaction.response.send_message(
                    f"Ticket type `{clean_key}` not found.", ephemeral=True
                )
                return
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild_id,
                event_type="ticket_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": f"type:{clean_key}:{rule_name}",
                    "old": old_val,
                    "new": parsed,
                },
            )

        if parsed is None:
            msg = (
                f"Cleared override for **`{rule_name}`** on **`{clean_key}`** "
                "(now inheriting server default)."
            )
        else:
            shown = (
                "off (override)"
                if rule_name == "inactivity_close_hours" and parsed == 0
                else _format_rule_display(rule_name, parsed)
            )
            msg = f"Updated **`{rule_name}`** on **`{clean_key}`** → {shown}."
        await interaction.response.send_message(
            msg,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rules_group.command(
        name="show", description="Show server default rules or a type's effective rules"
    )
    @app_commands.autocomplete(type_key=_type_key_autocomplete)
    @app_commands.describe(type_key="Optional ticket type key (omit to show server-wide defaults)")
    async def rules_show(
        self, interaction: discord.Interaction, type_key: str | None = None
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions() as session:
            settings: TicketSettings | None = await tickets_db.get_ticket_settings(
                session, interaction.guild_id
            )
            ticket_type: TicketType | None = None
            all_types: list[TicketType] = []
            if type_key is not None:
                ticket_type = await tickets_db.get_ticket_type_by_key(
                    session, interaction.guild_id, type_key.strip().lower()
                )
                if ticket_type is None:
                    await interaction.response.send_message(
                        f"Ticket type `{type_key}` not found.", ephemeral=True
                    )
                    return
            else:
                all_types = await tickets_db.list_ticket_types(session, interaction.guild_id)

        srv_layer = tickets_db.rule_layer_from_settings(settings)
        type_layer = tickets_db.rule_layer_from_type(ticket_type) if ticket_type else None
        resolved = resolve_rules(srv_layer, type_layer)

        title = (
            f"Ticket Rules — `{ticket_type.key}` ({ticket_type.label})"
            if ticket_type is not None
            else "Ticket Rules — Server Defaults"
        )
        embed = discord.Embed(title=title, color=discord.Color.blurple())
        for name in RULE_NAMES:
            val = getattr(resolved, name)
            suffix = ""
            if ticket_type is not None:
                raw_override = getattr(ticket_type, name)
                suffix = " *(override)*" if raw_override is not None else " *(inherited)*"
            embed.add_field(
                name=name,
                value=f"{_format_rule_display(name, val)}{suffix}",
                inline=name != "welcome_message",
            )

        warnings: list[str] = []
        if (
            getattr(getattr(self.bot, "settings", None), "enable_message_content_intent", True)
            is False
        ):
            warnings.append(
                "Message-content intent is disabled (`ENABLE_MESSAGE_CONTENT_INTENT=false`): "
                "closes still work, but transcripts will note that message content is unavailable."
            )
        if interaction.guild is not None:
            role_ids_to_check: list[int] = (
                list(ticket_type.manage_role_ids)
                if ticket_type is not None
                else sorted({rid for tt in all_types for rid in tt.manage_role_ids})
            )
            unmentionable = unmentionable_manage_roles(interaction.guild, role_ids_to_check)
            if unmentionable:
                role_mentions = ", ".join(r.mention for r in unmentionable)
                warnings.append(
                    "Non-mentionable manage role(s) without **Mention Everyone**: "
                    f"{role_mentions}. Welcome pings will not notify those roles."
                )
        if warnings:
            embed.add_field(
                name="⚠️ Warnings",
                value=truncate_text("\n".join(f"• {w}" for w in warnings), 1024),
                inline=False,
            )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # --- /tickets panel ------------------------------------------------------

    @tickets_group.command(
        name="panel", description="Post or refresh the 'Open a ticket' panel in a channel"
    )
    async def tickets_panel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        if await self._require_manage_tickets(interaction) is None:
            return
        assert interaction.guild is not None

        if interaction.guild.me is not None:
            perms = channel.permissions_for(interaction.guild.me)
            missing = [
                label
                for ok, label in (
                    (perms.view_channel, "View Channel"),
                    (perms.send_messages, "Send Messages"),
                    (perms.embed_links, "Embed Links"),
                )
                if not ok
            ]
            if missing:
                await interaction.response.send_message(
                    f"I am missing **{', '.join(missing)}** in {channel.mention}.",
                    ephemeral=True,
                )
                return

        async with self.bot.database.sessions() as session:
            enabled_types = await tickets_db.list_ticket_types(
                session, interaction.guild.id, enabled_only=True
            )
            settings = await tickets_db.get_ticket_settings(session, interaction.guild.id)

        if not enabled_types:
            await interaction.response.send_message(
                "No ticket types are enabled yet. Add manage roles and enable at least one type "
                "before posting the panel.",
                ephemeral=True,
            )
            return

        max_per_message = PANEL_MAX_SELECT_OPTIONS * PANEL_MAX_SELECTS_PER_MESSAGE
        message_chunks = [
            enabled_types[i : i + max_per_message]
            for i in range(0, len(enabled_types), max_per_message)
        ]
        total_messages = len(message_chunks)

        old_channel_id = settings.panel_channel_id if settings is not None else None
        old_message_ids = list(getattr(settings, "panel_message_ids", None) or ())
        same_channel = old_channel_id == channel.id

        persisted_ids: list[int] = list(old_message_ids) if same_channel else []
        new_message_ids: list[int] = []
        for msg_idx, chunk in enumerate(message_chunks):
            embed = _build_panel_embed(
                chunk,
                page_suffix=f"{msg_idx + 1}/{total_messages}" if total_messages > 1 else None,
            )
            view = TicketPanelView(
                interaction.guild.id,
                chunk,
                page_offset=msg_idx * PANEL_MAX_SELECTS_PER_MESSAGE,
            )

            posted: discord.Message | None = None
            if same_channel and msg_idx < len(old_message_ids):
                try:
                    existing = await channel.fetch_message(old_message_ids[msg_idx])
                    posted = await existing.edit(embed=embed, view=view)
                except discord.NotFound:
                    posted = None
                except (discord.HTTPException, TimeoutError) as exc:
                    await interaction.response.send_message(
                        f"Failed to update panel part {msg_idx + 1} ({type(exc).__name__}).",
                        ephemeral=True,
                    )
                    return

            if posted is None:
                try:
                    posted = await channel.send(
                        embed=embed,
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.HTTPException, TimeoutError) as exc:
                    prefix = (
                        f"Posted {len(new_message_ids)} part(s) of the panel, "
                        f"but failed on part {msg_idx + 1}"
                        if new_message_ids
                        else "Failed to post the ticket panel"
                    )
                    await interaction.response.send_message(
                        f"{prefix} ({type(exc).__name__}).",
                        ephemeral=True,
                    )
                    return

                if same_channel and msg_idx < len(persisted_ids):
                    persisted_ids[msg_idx] = posted.id
                else:
                    persisted_ids.append(posted.id)
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.set_panel_location(
                        session, interaction.guild.id, channel.id, list(persisted_ids)
                    )

            new_message_ids.append(posted.id)

        # Delete any leftover continuation messages from a previous larger panel in this channel.
        # Keep stale IDs in the stored list until they are deleted or confirmed NotFound.
        remaining_stale_ids: list[int] = []
        if same_channel and len(old_message_ids) > len(new_message_ids):
            for stale_id in old_message_ids[len(new_message_ids) :]:
                try:
                    stale_msg = await channel.fetch_message(stale_id)
                    await stale_msg.delete()
                except discord.NotFound:
                    continue
                except (discord.HTTPException, TimeoutError):
                    remaining_stale_ids.append(stale_id)

        # Panel moved to a new channel: best-effort removal of the old panel messages
        # (their buttons would still work, so a leftover is cosmetic, not a leak).
        if not same_channel and old_channel_id is not None and old_message_ids:
            old_channel = interaction.guild.get_channel(old_channel_id)
            if isinstance(old_channel, discord.TextChannel):
                for stale_id in old_message_ids:
                    try:
                        stale_msg = await old_channel.fetch_message(stale_id)
                        await stale_msg.delete()
                    except discord.NotFound:
                        continue
                    except (discord.HTTPException, TimeoutError):
                        LOGGER.warning(
                            "Could not delete old panel message %s in channel %s",
                            stale_id,
                            old_channel_id,
                        )

        final_message_ids = new_message_ids + remaining_stale_ids

        async with self.bot.database.sessions.begin() as session:
            await tickets_db.set_panel_location(
                session, interaction.guild.id, channel.id, final_message_ids
            )
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild.id,
                event_type="ticket_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": "panel",
                    "old": {
                        "channel_id": old_channel_id,
                        "message_ids": old_message_ids,
                    },
                    "new": {"channel_id": channel.id, "message_ids": final_message_ids},
                },
            )

        await interaction.response.send_message(
            f"Ticket panel posted/refreshed in {channel.mention} with {len(enabled_types)} "
            "enabled type(s).",
            ephemeral=True,
        )

    # --- /ticket commands (member / inside-ticket) ---------------------------

    @ticket_group.command(name="open", description="Open a new support ticket")
    @app_commands.autocomplete(type_key=_enabled_type_autocomplete)
    @app_commands.describe(type_key="Ticket type to open (optional if only one type is enabled)")
    async def ticket_open(
        self, interaction: discord.Interaction, type_key: str | None = None
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        async with self.bot.database.sessions() as session:
            enabled_types = await tickets_db.list_ticket_types(
                session, interaction.guild.id, enabled_only=True
            )

        if not enabled_types:
            await interaction.response.send_message(
                "No ticket types are currently available in this server.", ephemeral=True
            )
            return

        chosen: TicketType | None = None
        if type_key is None:
            if len(enabled_types) == 1:
                chosen = enabled_types[0]
            else:
                keys = ", ".join(f"`{t.key}`" for t in enabled_types)
                await interaction.response.send_message(
                    f"Please specify which ticket type to open: {keys}.", ephemeral=True
                )
                return
        else:
            needle = type_key.strip().lower()
            chosen = next((t for t in enabled_types if t.key == needle), None)
            if chosen is None:
                await interaction.response.send_message(
                    f"Ticket type `{type_key}` is not available.", ephemeral=True
                )
                return

        await interaction.response.defer(ephemeral=True)
        result = await self.service.open_ticket(
            interaction.guild,
            interaction.user,
            chosen.id,
            close_view_factory=TicketWelcomeView,
        )
        await interaction.followup.send(
            result.message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @ticket_group.command(name="close", description="Close the current ticket channel")
    @app_commands.describe(reason="Optional reason for closing (required if configured)")
    async def ticket_close(
        self, interaction: discord.Interaction, reason: str | None = None
    ) -> None:
        if interaction.guild is None or interaction.channel_id is None:
            await interaction.response.send_message(
                "This command can only be used inside a ticket channel.", ephemeral=True
            )
            return

        async with self.bot.database.sessions() as session:
            ticket = await tickets_db.get_ticket_by_channel(session, interaction.channel_id)
        if ticket is None or ticket.status != TicketStatus.OPEN.value:
            await interaction.response.send_message(
                "This channel is not an open ticket.", ephemeral=True
            )
            return

        await self._execute_close(interaction, ticket.id, reason=reason)

    @ticket_group.command(name="add", description="Add a member to this ticket (managers only)")
    @app_commands.describe(member="The member to grant access to this ticket")
    async def ticket_add(self, interaction: discord.Interaction, member: discord.Member) -> None:
        if (
            interaction.guild is None
            or not isinstance(interaction.channel, discord.TextChannel)
            or not isinstance(interaction.user, discord.Member)
        ):
            await interaction.response.send_message(
                "This command can only be used inside a ticket text channel.", ephemeral=True
            )
            return

        result = await self.service.add_member(
            interaction.guild,
            interaction.channel,
            actor=interaction.user,
            target=member,
        )
        await interaction.response.send_message(
            result.message,
            ephemeral=not result.ok,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @ticket_group.command(
        name="remove", description="Remove an added member from this ticket (managers only)"
    )
    @app_commands.describe(member="The member to remove from this ticket")
    async def ticket_remove(self, interaction: discord.Interaction, member: discord.Member) -> None:
        if (
            interaction.guild is None
            or not isinstance(interaction.channel, discord.TextChannel)
            or not isinstance(interaction.user, discord.Member)
        ):
            await interaction.response.send_message(
                "This command can only be used inside a ticket text channel.", ephemeral=True
            )
            return

        result = await self.service.remove_member(
            interaction.guild,
            interaction.channel,
            actor=interaction.user,
            target=member,
        )
        await interaction.response.send_message(
            result.message,
            ephemeral=not result.ok,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # --- Listeners & recovery loop -------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not self.service.is_open_ticket_channel(message.channel.id):
            return
        try:
            await self.service.record_activity(message.channel.id)
        except Exception:
            LOGGER.exception("Failed to update ticket activity for channel %s", message.channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        try:
            await self.service.handle_channel_deleted(channel.id)
        except Exception:
            LOGGER.exception("Failed to handle ticket channel delete for %s", channel.id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        try:
            await self.service.handle_opener_left(payload.guild_id, payload.user.id)
        except Exception:
            LOGGER.exception(
                "Failed to handle opener leave for guild=%s user=%s",
                payload.guild_id,
                payload.user.id,
            )

    @tasks.loop(minutes=RECOVERY_INTERVAL_MINUTES)
    async def recovery_loop(self) -> None:
        try:
            await self.service.run_recovery_tick()
        except Exception:
            LOGGER.exception("Ticket recovery loop tick failed")

    @recovery_loop.before_loop
    async def _before_recovery_loop(self) -> None:
        await self.bot.wait_until_ready()
        try:
            await self.service.hydrate_open_channels()
        except Exception:
            LOGGER.exception("Failed to hydrate open ticket channels at startup")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TicketsCog(bot))  # type: ignore[arg-type]
