"""Delegated role capability management: `/permissions grant|revoke|list|check`.

Per ECONOMY_SPEC.md:
- The guild owner is root economy administrator and cannot be locked out.
- The application owner (`BOT_OWNER_IDS`) has emergency support access.
- Roles granted `manage_permissions` may also manage grants.
- Discord's general Administrator permission does not grant economy access on
  its own — delegation happens explicitly through these commands.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.cogs._permissions import member_role_ids, resolve_capability
from shadow_bot.db import economy
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.authority import Authority, authority_of
from shadow_bot.domain.permissions import (
    CAPABILITY_DESCRIPTIONS,
    CAPABILITY_LABELS,
    LIMITED_CAPABILITIES,
    Capability,
    PermissionLimitError,
    format_limit,
    local_calendar_date,
    parse_optional_limit,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

CAPABILITY_CHOICES = [
    app_commands.Choice(name=CAPABILITY_LABELS[cap], value=cap.value) for cap in Capability
]


class PermissionsCog(commands.Cog):
    """Manage delegated role capabilities under `/permissions`."""

    group = app_commands.Group(
        name="permissions",
        description="Manage delegated economy role capabilities",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def _authorise(
        self, interaction: discord.Interaction
    ) -> tuple[GuildSettings, Authority] | None:
        assert interaction.guild_id is not None
        standing, _grant = await resolve_capability(
            self.bot, interaction, Capability.MANAGE_PERMISSIONS
        )
        if standing is Authority.NONE:
            await interaction.response.send_message(
                "You need the **Manage permissions** capability (or be the server owner) "
                "to change economy permissions.",
                ephemeral=True,
            )
            return None

        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)
        if settings is None:
            await interaction.response.send_message(
                "This server has no economy yet. The server owner can create one with `/setup`.",
                ephemeral=True,
            )
            return None
        return settings, standing

    @group.command(name="grant", description="Grant or update an economy capability for a role")
    @app_commands.describe(
        role="The Discord role receiving the capability",
        capability="Which economy capability to grant",
        per_action_limit=(
            "Optional max amount per action (e.g. `500`, `2.5k`, or omit for unlimited)"
        ),
        daily_limit="Optional max amount per local calendar day (omit for unlimited)",
    )
    @app_commands.choices(capability=CAPABILITY_CHOICES)
    async def grant(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        capability: app_commands.Choice[str],
        per_action_limit: str | None = None,
        daily_limit: str | None = None,
    ) -> None:
        authorised = await self._authorise(interaction)
        if authorised is None:
            return
        _settings, standing = authorised

        if role.is_default():
            await interaction.response.send_message(
                "Economy capabilities cannot be granted to `@everyone`. "
                "Create a dedicated staff role instead.",
                ephemeral=True,
            )
            return

        cap = Capability(capability.value)
        try:
            per_action = parse_optional_limit(per_action_limit, label="per-action limit")
            daily = parse_optional_limit(daily_limit, label="daily limit")
            if cap not in LIMITED_CAPABILITIES and (per_action is not None or daily is not None):
                await interaction.response.send_message(
                    f"`{CAPABILITY_LABELS[cap]}` does not use numeric limits — "
                    "leave `per_action_limit` and `daily_limit` unset.",
                    ephemeral=True,
                )
                return
        except PermissionLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        assert interaction.guild_id is not None
        try:
            async with self.bot.database.sessions.begin() as session:
                await permissions_db.grant_capability(
                    session,
                    interaction.guild_id,
                    role_id=role.id,
                    capability=cap,
                    per_action_limit=per_action,
                    daily_limit=daily,
                    actor_id=interaction.user.id,
                    authority=standing.value,
                )
                if cap is Capability.MANAGE_TICKETS:
                    await tickets_db.mark_transcript_overwrites_dirty(session, interaction.guild_id)
        except PermissionLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        sync_pending = False
        if cap is Capability.MANAGE_TICKETS and interaction.guild is not None:
            tickets_service = getattr(self.bot, "tickets", None)
            if tickets_service is not None:
                synced = await tickets_service.reconcile_transcript_overwrites(interaction.guild)
                sync_pending = not synced

        embed = discord.Embed(
            title="Capability granted",
            description=f"{role.mention} now holds **{CAPABILITY_LABELS[cap]}**.",
            color=discord.Color.green(),
        )
        if cap in LIMITED_CAPABILITIES:
            embed.add_field(name="Per-action limit", value=format_limit(per_action), inline=True)
            embed.add_field(name="Daily limit", value=format_limit(daily), inline=True)
        embed.add_field(name="Scope", value=CAPABILITY_DESCRIPTIONS[cap], inline=False)
        if sync_pending:
            embed.add_field(
                name="Channel sync",
                value="Discord channel sync pending; will retry automatically.",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        LOGGER.info(
            "permission_granted guild=%s actor=%s role=%s capability=%s per_action=%s daily=%s",
            interaction.guild_id,
            interaction.user.id,
            role.id,
            cap.value,
            per_action,
            daily,
        )

    @group.command(name="revoke", description="Revoke an economy capability from a role")
    @app_commands.describe(
        role="The Discord role losing the capability",
        capability="Which capability to revoke",
    )
    @app_commands.choices(capability=CAPABILITY_CHOICES)
    async def revoke(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        capability: app_commands.Choice[str],
    ) -> None:
        authorised = await self._authorise(interaction)
        if authorised is None:
            return
        _settings, standing = authorised

        cap = Capability(capability.value)
        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            removed = await permissions_db.revoke_capability(
                session,
                interaction.guild_id,
                role_id=role.id,
                capability=cap,
                actor_id=interaction.user.id,
                authority=standing.value,
            )
            if removed and cap is Capability.MANAGE_TICKETS:
                await tickets_db.mark_transcript_overwrites_dirty(session, interaction.guild_id)

        if not removed:
            await interaction.response.send_message(
                f"{role.mention} did not hold **{CAPABILITY_LABELS[cap]}**.",
                ephemeral=True,
            )
            return

        sync_pending = False
        if cap is Capability.MANAGE_TICKETS and interaction.guild is not None:
            tickets_service = getattr(self.bot, "tickets", None)
            if tickets_service is not None:
                synced = await tickets_service.reconcile_transcript_overwrites(interaction.guild)
                sync_pending = not synced

        reply = f"Revoked **{CAPABILITY_LABELS[cap]}** from {role.mention}."
        if sync_pending:
            reply += "\nDiscord channel sync pending; will retry automatically."
        await interaction.response.send_message(reply, ephemeral=True)
        LOGGER.info(
            "permission_revoked guild=%s actor=%s role=%s capability=%s",
            interaction.guild_id,
            interaction.user.id,
            role.id,
            cap.value,
        )

    @group.command(name="list", description="List delegated economy role capabilities")
    @app_commands.describe(role="Optional role to filter by")
    async def list_grants(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
    ) -> None:
        authorised = await self._authorise(interaction)
        if authorised is None:
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            rows = await permissions_db.list_grants(
                session, interaction.guild_id, role_id=role.id if role else None
            )

        if not rows:
            msg = (
                f"{role.mention} has no delegated economy capabilities."
                if role
                else "No roles have delegated economy capabilities yet. "
                "Only the server owner can administer the economy until grants are added."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        grouped: dict[int, list[str]] = {}
        for row in rows:
            try:
                cap = Capability(row.capability)
                label = CAPABILITY_LABELS[cap]
            except ValueError:
                cap = None
                label = row.capability
            if cap in LIMITED_CAPABILITIES:
                limit_note = (
                    f" (per action: {format_limit(row.per_action_limit)}, "
                    f"daily: {format_limit(row.daily_limit)})"
                )
            else:
                limit_note = ""
            grouped.setdefault(row.role_id, []).append(f"• **{label}**{limit_note}")

        sections = [f"<@&{role_id}>\n" + "\n".join(lines) for role_id, lines in grouped.items()]
        description = "\n\n".join(sections)
        if len(description) > 4000:
            description = description[:3997] + "..."
        embed = discord.Embed(
            title="Delegated economy permissions",
            description=description,
            color=discord.Color.blurple(),
        )
        embed.set_footer(
            text="The server owner always holds unlimited access and cannot be locked out."
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="check", description="Inspect effective economy capabilities for a member")
    @app_commands.describe(member="Whose effective capabilities to inspect (defaults to you)")
    async def check(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        target = member or interaction.user
        if target.id != interaction.user.id:
            standing, _ = await resolve_capability(
                self.bot, interaction, Capability.MANAGE_PERMISSIONS
            )
            if standing is Authority.NONE:
                await interaction.response.send_message(
                    "You can only check your own permissions. "
                    "Holders of **Manage permissions** can inspect other members.",
                    ephemeral=True,
                )
                return

        root = authority_of(
            target.id,
            guild_owner_id=interaction.guild.owner_id if interaction.guild else None,
            app_owner_ids=self.bot.settings.bot_owner_ids,
        )
        if root is not Authority.NONE:
            who = "Server owner" if root is Authority.GUILD_OWNER else "Application owner"
            embed = discord.Embed(
                title=f"{target.display_name}'s economy permissions",
                description=f"**{who}** — unlimited access to all capabilities.",
                color=discord.Color.gold(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        role_ids = member_role_ids(target)
        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)
            grants = await permissions_db.effective_grants_for_roles(
                session, interaction.guild_id, role_ids
            )
            usage_today: dict[Capability, int] = {}
            if grants and settings is not None:
                account = await economy.find_account(session, interaction.guild_id, target.id)
                if account is not None:
                    today = local_calendar_date(datetime.now(UTC), settings.timezone)
                    for cap in LIMITED_CAPABILITIES:
                        if cap in grants:
                            usage_today[cap] = await permissions_db.get_daily_usage(
                                session, account.id, cap, today
                            )

        if not grants:
            await interaction.response.send_message(
                f"{target.display_name} holds no delegated economy capabilities.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for cap in Capability:
            grant = grants.get(cap)
            if not grant or not grant.allowed:
                continue
            if cap in LIMITED_CAPABILITIES:
                used = usage_today.get(cap, 0)
                daily_text = (
                    f"{used:,} / {grant.daily_limit:,} used today"
                    if grant.daily_limit is not None
                    else "daily unlimited"
                )
                lines.append(
                    f"• **{CAPABILITY_LABELS[cap]}** — per action: "
                    f"{format_limit(grant.per_action_limit)} · {daily_text}"
                )
            else:
                lines.append(f"• **{CAPABILITY_LABELS[cap]}**")

        embed = discord.Embed(
            title=f"{target.display_name}'s economy permissions",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PermissionsCog(bot))  # type: ignore[arg-type]
