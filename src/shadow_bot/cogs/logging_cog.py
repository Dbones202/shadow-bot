"""Audit & server-event logging commands (`/logging`, `/audit search`), listeners, and loops."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy.exc import SQLAlchemyError

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import economy as economy_db
from shadow_bot.db import logging as logging_db
from shadow_bot.db import permissions as permissions_db
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.durations import relative_timestamp
from shadow_bot.domain.history import PAGE_SIZE, PageWindow, compute_page
from shadow_bot.domain.logging import (
    ALL_EVENT_TYPES,
    AUDIT_EVENT_RETENTION_DAYS,
    CATEGORY_REGISTRY,
    DEFAULT_CURRENCY_STYLE,
    DEFAULT_SETUP_CHANNEL_NAME,
    EMBED_DESCRIPTION_LIMIT,
    SERVER_LOG_RETENTION_DAYS,
    LogCategory,
    MessageContentMode,
    abbreviate_bot_message_content,
    format_unified_audit_line,
    truncate_text,
)
from shadow_bot.domain.permissions import CAPABILITY_LABELS, Capability
from shadow_bot.services.audit_log import AuditLogService

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

CONTENT_MODE_CHOICES = [
    app_commands.Choice(
        name="database (store content in DB, metadata in channel)", value="database"
    ),
    app_commands.Choice(name="channel (post content in channel, metadata in DB)", value="channel"),
]


def _bot_channel_perm_errors(
    guild: discord.Guild,
    channel: discord.TextChannel,
    *,
    require_embed: bool = True,
    require_attach_files: bool = True,
) -> list[str]:
    me = guild.me
    if me is None:
        return []
    perms = channel.permissions_for(me)
    missing: list[str] = []
    if not perms.view_channel:
        missing.append("View Channel")
    if not perms.send_messages:
        missing.append("Send Messages")
    if require_embed and not perms.embed_links:
        missing.append("Embed Links")
    if require_attach_files and not perms.attach_files:
        missing.append("Attach Files")
    return missing


def _overwrite_snapshot(
    overwrites: dict[Any, discord.PermissionOverwrite],
) -> dict[int, tuple[int, int]]:
    result: dict[int, tuple[int, int]] = {}
    for target, overwrite in overwrites.items():
        target_id = getattr(target, "id", None)
        if target_id is None:
            continue
        allow, deny = overwrite.pair()
        result[int(target_id)] = (allow.value, deny.value)
    return result


def _diff_channel(
    before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
) -> dict[str, dict[str, Any]]:
    changes: dict[str, dict[str, Any]] = {}
    if before.name != after.name:
        changes["name"] = {"before": before.name, "after": after.name}
    if getattr(before, "topic", None) != getattr(after, "topic", None):
        changes["topic"] = {
            "before": truncate_text(str(getattr(before, "topic", None) or ""), 120),
            "after": truncate_text(str(getattr(after, "topic", None) or ""), 120),
        }
    if getattr(before, "category_id", None) != getattr(after, "category_id", None):
        changes["category"] = {
            "before": getattr(before.category, "name", None),
            "after": getattr(after.category, "name", None),
        }
    if getattr(before, "nsfw", None) != getattr(after, "nsfw", None):
        changes["nsfw"] = {
            "before": getattr(before, "nsfw", None),
            "after": getattr(after, "nsfw", None),
        }
    if getattr(before, "slowmode_delay", None) != getattr(after, "slowmode_delay", None):
        changes["slowmode_delay"] = {
            "before": getattr(before, "slowmode_delay", None),
            "after": getattr(after, "slowmode_delay", None),
        }
    before_ov = _overwrite_snapshot(before.overwrites)
    after_ov = _overwrite_snapshot(after.overwrites)
    if before_ov != after_ov:
        added = len(after_ov.keys() - before_ov.keys())
        removed = len(before_ov.keys() - after_ov.keys())
        updated = sum(
            1 for tid in (before_ov.keys() & after_ov.keys()) if before_ov[tid] != after_ov[tid]
        )
        parts: list[str] = []
        if added:
            parts.append(f"+{added}")
        if removed:
            parts.append(f"-{removed}")
        if updated:
            parts.append(f"~{updated} updated")
        changes["overwrites"] = {
            "before": len(before_ov),
            "after": f"{len(after_ov)} ({', '.join(parts)})",
        }
    return changes


def _diff_role(before: discord.Role, after: discord.Role) -> dict[str, dict[str, Any]]:
    changes: dict[str, dict[str, Any]] = {}
    if before.name != after.name:
        changes["name"] = {"before": before.name, "after": after.name}
    if before.color != after.color:
        changes["color"] = {"before": str(before.color), "after": str(after.color)}
    if before.hoist != after.hoist:
        changes["hoist"] = {"before": before.hoist, "after": after.hoist}
    if before.mentionable != after.mentionable:
        changes["mentionable"] = {"before": before.mentionable, "after": after.mentionable}
    if before.permissions != after.permissions:
        added = [
            name for name, val in after.permissions if val and not getattr(before.permissions, name)
        ]
        removed = [
            name for name, val in before.permissions if val and not getattr(after.permissions, name)
        ]
        if added or removed:
            changes["permissions"] = {
                "before": f"-{', '.join(removed)}" if removed else "(unchanged)",
                "after": f"+{', '.join(added)}" if added else "(unchanged)",
            }
    return changes


class AuditSearchPagerView(discord.ui.View):
    """Prev/Next pager for `/audit search`, locked to the invoking viewer."""

    def __init__(
        self,
        cog: LoggingCog,
        *,
        viewer_id: int,
        guild_id: int,
        category: str | None,
        subject_id: int | None,
        actor_id: int | None,
        event_type: str | None,
        days: int,
        window: PageWindow,
    ) -> None:
        super().__init__(timeout=180)
        self._cog = cog
        self._viewer_id = viewer_id
        self._guild_id = guild_id
        self._category = category
        self._subject_id = subject_id
        self._actor_id = actor_id
        self._event_type = event_type
        self._days = days
        self._page = window.page
        self._sync_buttons(window)

    def _sync_buttons(self, window: PageWindow) -> None:
        self.prev_button.disabled = not window.has_prev
        self.next_button.disabled = not window.has_next

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._viewer_id:
            await interaction.response.send_message(
                "Run `/audit search` yourself to browse audit logs.", ephemeral=True
            )
            return False
        standing, _grant = await resolve_capability(
            self._cog.bot, interaction, Capability.VIEW_AUDIT
        )
        if standing is Authority.NONE:
            await interaction.response.send_message(
                "You no longer have the **View audit information** capability.", ephemeral=True
            )
            return False
        return True

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        embed, window = await self._cog._build_search_embed(
            guild_id=self._guild_id,
            category=self._category,
            subject_id=self._subject_id,
            actor_id=self._actor_id,
            event_type=self._event_type,
            days=self._days,
            page=self._page + delta,
        )
        self._page = window.page
        self._sync_buttons(window)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[AuditSearchPagerView]
    ) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[AuditSearchPagerView]
    ) -> None:
        await self._turn(interaction, 1)


class LoggingCog(commands.Cog):
    """Per-guild audit and server-event logging configuration, search, and event capture."""

    logging_group = app_commands.Group(
        name="logging",
        description="Configure server audit and event logging",
        guild_only=True,
    )

    audit_group = app_commands.Group(
        name="audit",
        description="Search bot-action and server-event audit logs",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot
        self.service: AuditLogService = getattr(bot, "audit_log", None) or AuditLogService(bot)

    async def cog_load(self) -> None:
        self.outbox_loop.start()
        self.purge_loop.start()

    async def cog_unload(self) -> None:
        self.outbox_loop.cancel()
        self.purge_loop.cancel()

    # --- Authorization helpers -----------------------------------------------

    async def _require_capability(
        self, interaction: discord.Interaction, capability: Capability
    ) -> Authority | None:
        standing, _grant = await resolve_capability(self.bot, interaction, capability)
        if standing is Authority.NONE:
            await interaction.response.send_message(
                f"You need the **{CAPABILITY_LABELS[capability]}** capability "
                "(or be the server owner) for this command.",
                ephemeral=True,
            )
            return None
        return standing

    # --- Autocompletes -------------------------------------------------------

    async def _category_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        needle = current.strip().lower()
        return [
            app_commands.Choice(name=f"{spec.label} ({spec.key.value})", value=spec.key.value)
            for spec in CATEGORY_REGISTRY.values()
            if not needle or needle in spec.key.value.lower() or needle in spec.label.lower()
        ][:25]

    async def _event_type_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        needle = current.strip().lower()
        return [
            app_commands.Choice(name=et, value=et)
            for et in ALL_EVENT_TYPES
            if not needle or needle in et.lower()
        ][:25]

    @staticmethod
    def _parse_category(raw: str) -> LogCategory | None:
        try:
            return LogCategory(raw.strip().lower())
        except ValueError:
            return None

    # --- /logging commands ---------------------------------------------------

    @logging_group.command(name="status", description="Show this server's logging configuration")
    async def status(self, interaction: discord.Interaction) -> None:
        if await self._require_capability(interaction, Capability.MANAGE_LOGGING) is None:
            return
        assert interaction.guild_id is not None

        settings = await self.service.ensure_settings(interaction.guild_id)
        cat_lines: list[str] = []
        for cat, spec in CATEGORY_REGISTRY.items():
            enabled = cat.value in settings.enabled_categories
            state = "ON" if enabled else "OFF"
            ch_id = settings.category_channels.get(cat.value)
            ch_text = f"<#{ch_id}>" if ch_id else "*no channel*"
            note = " *(DB always on)*" if spec.storage_always_on else ""
            cat_lines.append(f"• **{spec.label}** (`{cat.value}`): **{state}** — {ch_text}{note}")

        embed = discord.Embed(
            title="Server logging configuration",
            description="\n".join(cat_lines),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Message content mode",
            value=f"`{settings.message_content_mode.value}`",
            inline=True,
        )
        if settings.media_log_channel_id is not None:
            media_text = f"<#{settings.media_log_channel_id}>"
        elif self.bot.settings.media_log_channel_id is not None:
            media_text = f"Global fallback (<#{self.bot.settings.media_log_channel_id}>)"
        else:
            media_text = "*not set*"
        embed.add_field(name="Media log channel", value=media_text, inline=True)

        ignored = (
            ", ".join(f"<#{cid}>" for cid in sorted(settings.ignored_channel_ids))
            if settings.ignored_channel_ids
            else "*none*"
        )
        embed.add_field(name="Ignored channels", value=truncate_text(ignored, 1024), inline=False)

        warnings: list[str] = []
        if not self.bot.settings.enable_members_intent:
            warnings.append(
                "⚠️ `ENABLE_MEMBERS_INTENT` is disabled — `members` events will not arrive "
                "(member-leave anonymization and timeout fallback also depend on it)."
            )
        if not self.bot.settings.enable_message_content_intent:
            warnings.append(
                "ℹ️ `ENABLE_MESSAGE_CONTENT_INTENT` is disabled — message events log metadata "
                "only with content marked unavailable."
            )
        guild = interaction.guild
        me = getattr(guild, "me", None) if guild is not None else None
        if me is not None and not me.guild_permissions.view_audit_log:
            warnings.append(
                "⚠️ Missing **View Audit Log** permission — kicks will appear as member leaves "
                "and moderation actors are unknown."
            )
        if warnings:
            embed.add_field(
                name="Intent & permission notices", value="\n".join(warnings), inline=False
            )

        embed.set_footer(
            text=(
                f"Retention (fixed): {SERVER_LOG_RETENTION_DAYS} days for server events · "
                f"{AUDIT_EVENT_RETENTION_DAYS} days for bot actions"
            )
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @logging_group.command(name="enable", description="Enable a logging category")
    @app_commands.describe(category="Which logging category to enable")
    @app_commands.autocomplete(category=_category_autocomplete)
    async def enable(self, interaction: discord.Interaction, category: str) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        cat = self._parse_category(category)
        if cat is None:
            await interaction.response.send_message(
                f"Unknown logging category `{category}`.", ephemeral=True
            )
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            _settings, changed = await logging_db.set_category_enabled(
                session, interaction.guild_id, cat, enabled=True
            )
            if changed:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="logging_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": f"category.{cat.value}",
                        "old": "disabled",
                        "new": "enabled",
                        "actor_user_id": str(interaction.user.id),
                        "authority": standing.value,
                    },
                )
        self.service.invalidate(interaction.guild_id)

        spec = CATEGORY_REGISTRY[cat]
        msg = (
            f"Enabled **{spec.label}** (`{cat.value}`)."
            if changed
            else f"**{spec.label}** (`{cat.value}`) is already enabled."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @logging_group.command(name="disable", description="Disable a logging category")
    @app_commands.describe(category="Which logging category to disable")
    @app_commands.autocomplete(category=_category_autocomplete)
    async def disable(self, interaction: discord.Interaction, category: str) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        cat = self._parse_category(category)
        if cat is None:
            await interaction.response.send_message(
                f"Unknown logging category `{category}`.", ephemeral=True
            )
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            _settings, changed = await logging_db.set_category_enabled(
                session, interaction.guild_id, cat, enabled=False
            )
            if changed:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="logging_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": f"category.{cat.value}",
                        "old": "enabled",
                        "new": "disabled",
                        "actor_user_id": str(interaction.user.id),
                        "authority": standing.value,
                    },
                )
        self.service.invalidate(interaction.guild_id)

        spec = CATEGORY_REGISTRY[cat]
        if cat is LogCategory.BOT_ACTIONS:
            note = (
                " Note: `bot_actions` cannot be disabled for database storage — "
                "disabling it only stops channel posts."
            )
        else:
            note = ""
        msg = (
            f"Disabled **{spec.label}** (`{cat.value}`).{note}"
            if changed
            else f"**{spec.label}** (`{cat.value}`) is already disabled.{note}"
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @logging_group.command(name="channel", description="Set or clear a category's log channel")
    @app_commands.describe(
        category="Which logging category to route",
        channel="Text channel to post to (omit to clear)",
    )
    @app_commands.autocomplete(category=_category_autocomplete)
    async def channel(
        self,
        interaction: discord.Interaction,
        category: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        cat = self._parse_category(category)
        if cat is None:
            await interaction.response.send_message(
                f"Unknown logging category `{category}`.", ephemeral=True
            )
            return

        assert interaction.guild is not None and interaction.guild_id is not None
        if channel is not None:
            missing = _bot_channel_perm_errors(interaction.guild, channel, require_embed=True)
            if missing:
                await interaction.response.send_message(
                    f"I cannot post to {channel.mention} — missing permissions: "
                    f"**{', '.join(missing)}**.",
                    ephemeral=True,
                )
                return

        new_id = channel.id if channel is not None else None
        async with self.bot.database.sessions.begin() as session:
            _settings, old_id = await logging_db.set_category_channel(
                session, interaction.guild_id, cat, new_id
            )
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild_id,
                event_type="logging_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": f"channel.{cat.value}",
                    "old": old_id,
                    "new": new_id,
                    "actor_user_id": str(interaction.user.id),
                    "authority": standing.value,
                },
            )
        self.service.invalidate(interaction.guild_id)

        spec = CATEGORY_REGISTRY[cat]
        if channel is not None:
            await interaction.response.send_message(
                f"Routed **{spec.label}** (`{cat.value}`) to {channel.mention}.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Cleared log channel for **{spec.label}** (`{cat.value}`).", ephemeral=True
            )

    @logging_group.command(
        name="setup",
        description="Create a private log channel and route all enabled categories to it",
    )
    @app_commands.describe(
        category_channel_name="Name for the private log channel (default: audit-logs)"
    )
    async def setup_channel(
        self,
        interaction: discord.Interaction,
        category_channel_name: str = DEFAULT_SETUP_CHANNEL_NAME,
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        assert interaction.guild is not None and interaction.guild_id is not None
        guild = interaction.guild

        async with self.bot.database.sessions() as session:
            audit_grants = await permissions_db.list_grants(
                session, guild.id, capability=Capability.VIEW_AUDIT
            )

        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
        }
        if guild.me is not None:
            overwrites[guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
            )
        if guild.owner is not None:
            overwrites[guild.owner] = discord.PermissionOverwrite(view_channel=True)

        for grant in audit_grants:
            role = guild.get_role(grant.role_id)
            if role is not None:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=False
                )

        clean_name = category_channel_name.strip() or DEFAULT_SETUP_CHANNEL_NAME
        try:
            created = await guild.create_text_channel(
                name=clean_name[:100],
                overwrites=overwrites,
                reason=f"Shadow Bot /logging setup by {interaction.user}",
            )
        except discord.HTTPException as exc:
            await interaction.response.send_message(
                f"Could not create channel `{clean_name}` (make sure I have **Manage Channels**): "
                f"{exc}",
                ephemeral=True,
            )
            return

        async with self.bot.database.sessions.begin() as session:
            settings, previous = await logging_db.route_enabled_categories_to_channel(
                session, guild.id, created.id
            )
            await logging_db.record_bot_audit_event(
                session,
                guild.id,
                event_type="logging_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": "setup",
                    "old": previous,
                    "new": {
                        "channel_id": created.id,
                        "categories": list(settings.enabled_categories),
                    },
                    "actor_user_id": str(interaction.user.id),
                    "authority": standing.value,
                },
            )
        self.service.invalidate(guild.id)

        routed = ", ".join(f"`{c}`" for c in settings.enabled_categories)
        await interaction.response.send_message(
            f"Created private log channel {created.mention} and routed enabled categories "
            f"({routed}) to it.\n"
            "Note: future `view_audit` permission grants do not automatically update this "
            "channel's overwrites.",
            ephemeral=True,
        )

    @logging_group.command(
        name="content_mode",
        description="Choose whether edited/deleted message text lives in the channel or database",
    )
    @app_commands.describe(mode="Where full edited/deleted message content is stored")
    @app_commands.choices(mode=CONTENT_MODE_CHOICES)
    async def content_mode(
        self, interaction: discord.Interaction, mode: app_commands.Choice[str]
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        assert interaction.guild_id is not None
        new_mode = MessageContentMode(mode.value)

        async with self.bot.database.sessions.begin() as session:
            _settings, old_mode = await logging_db.set_content_mode(
                session, interaction.guild_id, new_mode
            )
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild_id,
                event_type="logging_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": "message_content_mode",
                    "old": old_mode,
                    "new": new_mode.value,
                    "actor_user_id": str(interaction.user.id),
                    "authority": standing.value,
                },
            )
        self.service.invalidate(interaction.guild_id)

        await interaction.response.send_message(
            f"Message content mode set to **`{new_mode.value}`**.\n"
            "• **`database`**: full edited/deleted text is stored in the database for 15 days "
            "(viewable via `/audit search`) and channel posts show metadata only.\n"
            "• **`channel`**: full edited/deleted text is posted to your log channel and the "
            "database stores metadata only.",
            ephemeral=True,
        )

    @logging_group.command(name="ignore", description="Exclude a channel from server-event logging")
    @app_commands.describe(channel="Channel to ignore")
    async def ignore_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions.begin() as session:
            _settings, added = await logging_db.add_ignored_channel(
                session, interaction.guild_id, channel.id
            )
            if added:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="logging_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": "ignored_channels",
                        "old": None,
                        "new": f"+{channel.id}",
                        "actor_user_id": str(interaction.user.id),
                        "authority": standing.value,
                    },
                )
        self.service.invalidate(interaction.guild_id)

        msg = (
            f"Added {channel.mention} to ignored channels."
            if added
            else f"{channel.mention} is already ignored."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @logging_group.command(name="unignore", description="Re-include an ignored channel in logging")
    @app_commands.describe(channel="Channel to stop ignoring")
    async def unignore_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions.begin() as session:
            _settings, removed = await logging_db.remove_ignored_channel(
                session, interaction.guild_id, channel.id
            )
            if removed:
                await logging_db.record_bot_audit_event(
                    session,
                    interaction.guild_id,
                    event_type="logging_config_changed",
                    actor_user_id=interaction.user.id,
                    details={
                        "setting": "ignored_channels",
                        "old": f"-{channel.id}",
                        "new": None,
                        "actor_user_id": str(interaction.user.id),
                        "authority": standing.value,
                    },
                )
        self.service.invalidate(interaction.guild_id)

        msg = (
            f"Removed {channel.mention} from ignored channels."
            if removed
            else f"{channel.mention} was not ignored."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @logging_group.command(
        name="media_channel",
        description="Set or clear this server's dedicated media log channel",
    )
    @app_commands.describe(channel="Channel for media request/issue logs (omit to use global)")
    async def media_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        standing = await self._require_capability(interaction, Capability.MANAGE_LOGGING)
        if standing is None:
            return
        assert interaction.guild is not None and interaction.guild_id is not None

        if channel is not None:
            missing = _bot_channel_perm_errors(
                interaction.guild, channel, require_embed=False, require_attach_files=False
            )
            if missing:
                await interaction.response.send_message(
                    f"I cannot post to {channel.mention} — missing permissions: "
                    f"**{', '.join(missing)}**.",
                    ephemeral=True,
                )
                return

        new_id = channel.id if channel is not None else None
        async with self.bot.database.sessions.begin() as session:
            _settings, old_id = await logging_db.set_media_log_channel(
                session, interaction.guild_id, new_id
            )
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild_id,
                event_type="logging_config_changed",
                actor_user_id=interaction.user.id,
                details={
                    "setting": "media_log_channel_id",
                    "old": old_id,
                    "new": new_id,
                    "actor_user_id": str(interaction.user.id),
                    "authority": standing.value,
                },
            )
        self.service.invalidate(interaction.guild_id)

        if channel is not None:
            await interaction.response.send_message(
                f"Media logs for this server will now post to {channel.mention}.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "Cleared this server's media log channel; restored global fallback.",
                ephemeral=True,
            )

    # --- /audit search -------------------------------------------------------

    async def _build_search_embed(
        self,
        *,
        guild_id: int,
        category: str | None,
        subject_id: int | None,
        actor_id: int | None,
        event_type: str | None,
        days: int,
        page: int,
    ) -> tuple[discord.Embed, PageWindow]:
        requested_page = max(1, page)
        offset = (requested_page - 1) * PAGE_SIZE
        log_settings = await self.service.get_settings(guild_id)

        async with self.bot.database.sessions() as session:
            guild_settings = await economy_db.get_settings(session, guild_id)
            style = (
                CurrencyStyle.from_settings(guild_settings)
                if guild_settings is not None
                else DEFAULT_CURRENCY_STYLE
            )
            entries, total = await logging_db.search_unified_audit(
                session,
                guild_id,
                category=category,
                subject_user_id=subject_id,
                actor_user_id=actor_id,
                event_type=event_type,
                days=days,
                limit=PAGE_SIZE,
                offset=offset,
            )
            window = compute_page(requested_page, total, page_size=PAGE_SIZE)
            if total > 0 and window.page != requested_page:
                entries, total = await logging_db.search_unified_audit(
                    session,
                    guild_id,
                    category=category,
                    subject_user_id=subject_id,
                    actor_user_id=actor_id,
                    event_type=event_type,
                    days=days,
                    limit=window.limit,
                    offset=window.offset,
                )

        title_parts = [f"Audit search (last {days}d)"]
        if category:
            title_parts.append(category)
        if event_type:
            title_parts.append(event_type)
        title = truncate_text(" — ".join(title_parts), 256)

        if not entries:
            description = "No matching audit events found."
        else:
            lines = [
                format_unified_audit_line(
                    entry, style, content_mode=log_settings.message_content_mode
                )
                for entry in entries
            ]
            description = truncate_text("\n".join(lines), EMBED_DESCRIPTION_LIMIT)

        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        word = "event" if total == 1 else "events"
        embed.set_footer(text=f"Page {window.page} of {window.total_pages} · {total:,} {word}")
        return embed, window

    @audit_group.command(name="search", description="Search bot-action and server-event logs")
    @app_commands.describe(
        category="Filter by logging category",
        member="Filter by affected member",
        actor="Filter by acting member",
        event_type="Filter by specific event type",
        days="Lookback window in days (1–365, default 7)",
    )
    @app_commands.autocomplete(
        category=_category_autocomplete,
        event_type=_event_type_autocomplete,
    )
    async def search(
        self,
        interaction: discord.Interaction,
        category: str | None = None,
        member: discord.Member | None = None,
        actor: discord.Member | None = None,
        event_type: str | None = None,
        days: app_commands.Range[int, 1, 365] = 7,
    ) -> None:
        if await self._require_capability(interaction, Capability.VIEW_AUDIT) is None:
            return
        assert interaction.guild_id is not None

        cat_val: str | None = None
        if category is not None:
            parsed = self._parse_category(category)
            if parsed is None:
                await interaction.response.send_message(
                    f"Unknown logging category `{category}`.", ephemeral=True
                )
                return
            cat_val = parsed.value

        subject_id = member.id if member is not None else None
        actor_id = actor.id if actor is not None else None

        embed, window = await self._build_search_embed(
            guild_id=interaction.guild_id,
            category=cat_val,
            subject_id=subject_id,
            actor_id=actor_id,
            event_type=event_type,
            days=days,
            page=1,
        )
        if window.total_pages > 1:
            view = AuditSearchPagerView(
                self,
                viewer_id=interaction.user.id,
                guild_id=interaction.guild_id,
                category=cat_val,
                subject_id=subject_id,
                actor_id=actor_id,
                event_type=event_type,
                days=days,
                window=window,
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # --- Background loops ----------------------------------------------------

    @tasks.loop(seconds=15)
    async def outbox_loop(self) -> None:
        try:
            await self.service.flush_outbox()
        except Exception:
            LOGGER.exception("Audit outbox flush failed")

    @outbox_loop.before_loop
    async def _wait_ready_outbox(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def purge_loop(self) -> None:
        try:
            await self.service.run_retention_purge()
        except Exception:
            LOGGER.exception("Audit retention purge failed")

    @purge_loop.before_loop
    async def _wait_ready_purge(self) -> None:
        await self.bot.wait_until_ready()

    # --- Server-event listeners ----------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self.service.record_server_event(
            member.guild,
            LogCategory.MEMBERS,
            "member_join",
            subject_id=member.id,
            details={"account_created_at": relative_timestamp(member.created_at)},
        )

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        await self.service.record_server_event(
            guild,
            LogCategory.MEMBERS,
            "member_leave",
            subject_id=payload.user.id,
            details={"username": str(payload.user)},
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.nick != after.nick:
            await self.service.record_server_event(
                after.guild,
                LogCategory.MEMBERS,
                "member_nick_change",
                subject_id=after.id,
                details={"before": before.nick, "after": after.nick},
            )

        before_role_ids = {r.id for r in before.roles}
        after_role_ids = {r.id for r in after.roles}
        if before_role_ids != after_role_ids:
            added = sorted(after_role_ids - before_role_ids)
            removed = sorted(before_role_ids - after_role_ids)
            await self.service.record_server_event(
                after.guild,
                LogCategory.MEMBERS,
                "member_roles_change",
                subject_id=after.id,
                details={"added_role_ids": added, "removed_role_ids": removed},
            )

        # Timeout fallback when the bot lacks View Audit Log (so on_audit_log_entry_create
        # will not arrive).
        if before.timed_out_until != after.timed_out_until:
            me = after.guild.me
            if me is None or not me.guild_permissions.view_audit_log:
                if after.timed_out_until is not None:
                    await self.service.record_server_event(
                        after.guild,
                        LogCategory.MODERATION,
                        "member_timeout",
                        actor_id=None,
                        subject_id=after.id,
                        details={
                            "actor_unknown": True,
                            "until": relative_timestamp(after.timed_out_until),
                        },
                    )
                else:
                    await self.service.record_server_event(
                        after.guild,
                        LogCategory.MODERATION,
                        "member_timeout_removed",
                        actor_id=None,
                        subject_id=after.id,
                        details={"actor_unknown": True},
                    )

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        target_id = getattr(entry.target, "id", None)
        actor_id = entry.user_id
        details: dict[str, Any] = {}
        if entry.reason:
            details["reason"] = entry.reason

        if entry.action is discord.AuditLogAction.ban:
            event_type = "member_ban"
        elif entry.action is discord.AuditLogAction.unban:
            event_type = "member_unban"
        elif entry.action is discord.AuditLogAction.kick:
            event_type = "member_kick"
        elif entry.action is discord.AuditLogAction.member_update:
            before_until = getattr(entry.before, "timed_out_until", None)
            after_until = getattr(entry.after, "timed_out_until", None)
            if before_until == after_until:
                return
            if after_until is not None:
                event_type = "member_timeout"
                details["until"] = relative_timestamp(after_until)
            else:
                event_type = "member_timeout_removed"
        else:
            return

        await self.service.record_server_event(
            guild,
            LogCategory.MODERATION,
            event_type,
            actor_id=actor_id,
            subject_id=target_id,
            details=details,
        )

    @commands.Cog.listener()
    async def on_member_ban(
        self, guild: discord.Guild, user: discord.User | discord.Member
    ) -> None:
        me = guild.me
        if me is not None and me.guild_permissions.view_audit_log:
            return
        await self.service.record_server_event(
            guild,
            LogCategory.MODERATION,
            "member_ban",
            actor_id=None,
            subject_id=user.id,
            details={"actor_unknown": True},
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        me = guild.me
        if me is not None and me.guild_permissions.view_audit_log:
            return
        await self.service.record_server_event(
            guild,
            LogCategory.MODERATION,
            "member_unban",
            actor_id=None,
            subject_id=user.id,
            details={"actor_unknown": True},
        )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        self.service.forget_guild(guild.id)

    async def _is_own_log_post(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        *,
        cached_message: discord.Message | None = None,
        raw_author_id: int | None = None,
    ) -> bool:
        """Return True if this event refers to one of Shadow Bot's own log-channel posts."""
        bot_uid = self.bot.user.id if self.bot.user is not None else None
        if cached_message is not None:
            if bot_uid is None or cached_message.author.id != bot_uid:
                return False
            return await self.service.is_configured_log_channel(guild_id, channel_id)

        if self.service.is_own_log_message(message_id):
            return True
        if bot_uid is not None and raw_author_id == bot_uid:
            return await self.service.is_configured_log_channel(guild_id, channel_id)
        return False

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id is None:
            return
        if self._is_ticket_channel(payload.channel_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        cached = payload.cached_message
        author_id: int | None = None
        is_bot = False
        if cached is not None:
            author_id = cached.author.id
            is_bot = cached.author.bot
        else:
            raw_author = payload.data.get("author")
            if isinstance(raw_author, dict) and raw_author.get("id"):
                try:
                    author_id = int(raw_author["id"])
                except (TypeError, ValueError):
                    author_id = None
                is_bot = bool(raw_author.get("bot"))

        if await self._is_own_log_post(
            guild.id,
            payload.channel_id,
            payload.message_id,
            cached_message=cached,
            raw_author_id=author_id,
        ):
            return

        after_text = payload.data.get("content")
        details: dict[str, Any] = {"message_id": payload.message_id, "is_bot": is_bot}
        content: dict[str, Any] | None = None

        if not self.bot.settings.enable_message_content_intent or cached is None:
            details["content_unavailable"] = True
        else:
            cached_attachments = list(getattr(cached, "attachments", None) or ())
            before_att_keys = [
                (
                    str(getattr(att, "id", "") or ""),
                    str(getattr(att, "filename", "") or ""),
                    str(getattr(att, "description", None) or ""),
                )
                for att in cached_attachments
            ]
            before_attachments = [
                (f"{getattr(att, 'url', '') or getattr(att, 'filename', '')} ({att.description})")
                if getattr(att, "description", None)
                else str(getattr(att, "url", "") or getattr(att, "filename", ""))
                for att in cached_attachments
            ]
            raw_after_attachments = payload.data.get("attachments")
            after_att_keys: list[tuple[str, str, str]] | None = None
            after_attachments: list[str] | None = None
            if isinstance(raw_after_attachments, list):
                dict_atts = [att for att in raw_after_attachments if isinstance(att, dict)]
                after_att_keys = [
                    (
                        str(att.get("id") or ""),
                        str(att.get("filename") or ""),
                        str(att.get("description") or ""),
                    )
                    for att in dict_atts
                ]
                after_attachments = [
                    f"{att.get('url') or att.get('filename') or ''} ({att['description']})"
                    if att.get("description")
                    else str(att.get("url") or att.get("filename") or "")
                    for att in dict_atts
                ]
            attachments_changed = after_att_keys is not None and before_att_keys != after_att_keys

            if after_text is not None and cached.content == after_text and not attachments_changed:
                # Ignore embed-only unfurl updates where neither text nor attachments changed.
                return
            content = {
                "before": cached.content,
                "after": after_text if isinstance(after_text, str) else cached.content,
            }
            if attachments_changed:
                content["attachments_before"] = before_attachments
                content["attachments_after"] = after_attachments
            if is_bot:
                content = abbreviate_bot_message_content(content)

        await self.service.record_server_event(
            guild,
            LogCategory.MESSAGES,
            "message_edit",
            actor_id=author_id,
            subject_id=author_id,
            channel_id=payload.channel_id,
            details=details,
            content=content,
        )

    def _is_ticket_channel(self, channel_id: int) -> bool:
        tickets_service = getattr(self.bot, "tickets", None)
        if tickets_service is not None and callable(
            getattr(tickets_service, "is_ticket_channel", None)
        ):
            return bool(tickets_service.is_ticket_channel(channel_id))
        return False

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        if self._is_ticket_channel(payload.channel_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        cached = payload.cached_message
        if await self._is_own_log_post(
            guild.id,
            payload.channel_id,
            payload.message_id,
            cached_message=cached,
        ):
            return
        author_id = cached.author.id if cached is not None else None
        is_bot = cached.author.bot if cached is not None else False

        details: dict[str, Any] = {"message_id": payload.message_id, "is_bot": is_bot}
        content: dict[str, Any] | None = None

        if not self.bot.settings.enable_message_content_intent or cached is None:
            details["content_unavailable"] = True
        else:
            content = {
                "content": cached.content,
                "attachments": [att.url for att in cached.attachments],
            }
            if is_bot:
                content = abbreviate_bot_message_content(content)

        await self.service.record_server_event(
            guild,
            LogCategory.MESSAGES,
            "message_delete",
            actor_id=None,
            subject_id=author_id,
            channel_id=payload.channel_id,
            details=details,
            content=content,
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        if self._is_ticket_channel(payload.channel_id):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        message_ids = list(payload.message_ids)
        if await self.service.is_configured_log_channel(guild.id, payload.channel_id):
            bot_uid = self.bot.user.id if self.bot.user is not None else None
            cached_by_id = {m.id: m for m in (getattr(payload, "cached_messages", None) or ())}
            message_ids = [
                mid
                for mid in message_ids
                if not (
                    self.service.is_own_log_message(mid)
                    or (
                        mid in cached_by_id
                        and bot_uid is not None
                        and cached_by_id[mid].author.id == bot_uid
                    )
                )
            ]
            if not message_ids:
                return
        await self.service.record_server_event(
            guild,
            LogCategory.MESSAGES,
            "message_bulk_delete",
            channel_id=payload.channel_id,
            details={"count": len(message_ids)},
        )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self.service.record_server_event(
            channel.guild,
            LogCategory.SERVER,
            "channel_create",
            channel_id=channel.id,
            details={"name": channel.name, "channel_type": str(channel.type)},
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.service.record_server_event(
            channel.guild,
            LogCategory.SERVER,
            "channel_delete",
            channel_id=channel.id,
            details={"name": channel.name, "channel_type": str(channel.type)},
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        changes = _diff_channel(before, after)
        if not changes:
            return
        await self.service.record_server_event(
            after.guild,
            LogCategory.SERVER,
            "channel_update",
            channel_id=after.id,
            details={"name": after.name, "channel_type": str(after.type), "changes": changes},
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self.service.record_server_event(
            role.guild,
            LogCategory.SERVER,
            "role_create",
            details={"role_id": role.id, "name": role.name},
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self.service.record_server_event(
            role.guild,
            LogCategory.SERVER,
            "role_delete",
            details={"role_id": role.id, "name": role.name},
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        changes = _diff_role(before, after)
        if not changes:
            return
        await self.service.record_server_event(
            after.guild,
            LogCategory.SERVER,
            "role_update",
            details={"role_id": after.id, "name": after.name, "changes": changes},
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if before.channel is None and after.channel is not None:
            await self.service.record_server_event(
                member.guild,
                LogCategory.VOICE,
                "voice_join",
                subject_id=member.id,
                channel_id=after.channel.id,
            )
        elif before.channel is not None and after.channel is None:
            await self.service.record_server_event(
                member.guild,
                LogCategory.VOICE,
                "voice_leave",
                subject_id=member.id,
                channel_id=before.channel.id,
            )
        elif (
            before.channel is not None
            and after.channel is not None
            and before.channel.id != after.channel.id
        ):
            try:
                settings = await self.service.get_settings(member.guild.id)
            except SQLAlchemyError as exc:
                orig = getattr(exc, "orig", None)
                LOGGER.warning(
                    "Failed to load log settings for guild=%s category=voice "
                    "event_type=voice_move error=%s sqlstate=%s",
                    member.guild.id,
                    type(exc).__name__,
                    getattr(orig, "sqlstate", None),
                )
                return
            if before.channel.id in settings.ignored_channel_ids:
                return
            await self.service.record_server_event(
                member.guild,
                LogCategory.VOICE,
                "voice_move",
                subject_id=member.id,
                channel_id=after.channel.id,
                details={"from_channel_id": before.channel.id},
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LoggingCog(bot))  # type: ignore[arg-type]
