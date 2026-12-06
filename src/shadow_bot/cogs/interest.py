"""Automated weekly bank interest: `/interest set|enable|disable|show` + scheduler.

Administrators configure a per-guild weekly rate, weekday, and local time in
the guild's configured IANA timezone. A 5-minute background loop pays any due
period at most once, relying on `interest_runs`'s unique `(guild_id,
period_start_utc)` constraint so restarts can never double-pay.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from shadow_bot.db import economy
from shadow_bot.db import interest as interest_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.amounts import CurrencyStyle, format_money
from shadow_bot.domain.authority import has_admin_permission, is_economy_admin
from shadow_bot.domain.durations import relative_timestamp
from shadow_bot.domain.interest import (
    WEEKDAYS,
    InterestError,
    format_interest_rate,
    format_local_time,
    is_period_due,
    most_recent_period_start_utc,
    next_period_start_utc,
    parse_interest_rate,
    parse_local_time,
    weekday_name,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

#: How often the scheduler checks for due weekly interest periods.
POLL_MINUTES = 5

WEEKDAY_CHOICES = [
    app_commands.Choice(name=name, value=index) for index, name in enumerate(WEEKDAYS)
]


class InterestCog(commands.Cog):
    """Per-guild weekly bank interest configuration and background payout loop."""

    group = app_commands.Group(
        name="interest",
        description="Configure automated weekly bank interest",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.check_due_interest.start()

    async def cog_unload(self) -> None:
        self.check_due_interest.cancel()

    # --- Guards --------------------------------------------------------------

    async def _authorise(self, interaction: discord.Interaction) -> GuildSettings | None:
        assert interaction.guild_id is not None
        if not is_economy_admin(
            interaction.user.id,
            guild_owner_id=interaction.guild.owner_id if interaction.guild else None,
            app_owner_ids=self.bot.settings.bot_owner_ids,
            has_administrator=has_admin_permission(interaction.user),
        ):
            await interaction.response.send_message(
                "You need Administrator permission to configure bank interest.",
                ephemeral=True,
            )
            return None

        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)
        if settings is None:
            await interaction.response.send_message(
                "This server has no economy yet. Run `/setup` first.", ephemeral=True
            )
            return None
        return settings

    # --- Commands ------------------------------------------------------------

    @group.command(name="set", description="Configure the weekly bank interest rate and schedule")
    @app_commands.describe(
        rate="Weekly rate on positive bank balances, e.g. `2.5%` or `0.025`",
        weekday="Day of the week to pay interest (in the server's timezone)",
        time="Local time of day, e.g. `00:00`, `18:30`, or `9am`",
        enabled="Whether to turn interest on immediately (defaults to True)",
    )
    @app_commands.choices(weekday=WEEKDAY_CHOICES)
    async def set_policy(
        self,
        interaction: discord.Interaction,
        rate: str,
        weekday: app_commands.Choice[int],
        time: str = "00:00",
        enabled: bool = True,
    ) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return

        try:
            parsed_rate = parse_interest_rate(rate)
            parsed_time = parse_local_time(time)
            now = datetime.now(UTC)
            next_run = next_period_start_utc(
                now,
                weekday=weekday.value,
                local_time=parsed_time,
                timezone_name=settings.timezone,
            )
        except InterestError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            await interest_db.upsert_policy(
                session,
                interaction.guild_id,
                rate=parsed_rate,
                weekday=weekday.value,
                local_time=parsed_time,
                enabled=enabled,
                now=now,
            )
            accounts_est, total_est = await interest_db.preview_interest(
                session, interaction.guild_id, rate=parsed_rate
            )

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(
            title="Bank interest configured",
            color=discord.Color.green() if enabled else discord.Color.orange(),
        )
        embed.add_field(name="Rate", value=format_interest_rate(parsed_rate), inline=True)
        embed.add_field(
            name="Schedule",
            value=f"{weekday_name(weekday.value)} at {format_local_time(parsed_time)} "
            f"({settings.timezone})",
            inline=True,
        )
        embed.add_field(name="Status", value="Enabled" if enabled else "Disabled", inline=True)
        if enabled:
            embed.add_field(name="Next payout", value=relative_timestamp(next_run), inline=True)
        embed.add_field(
            name="Current-balance estimate",
            value=f"{accounts_est:,} account(s) · {format_money(total_est, style)}",
            inline=False,
        )
        embed.set_footer(text="Applies only to positive bank balances; rounded half-up.")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        LOGGER.info(
            "interest_set guild=%s actor=%s rate=%s weekday=%s time=%s enabled=%s",
            interaction.guild_id,
            interaction.user.id,
            parsed_rate,
            weekday.value,
            format_local_time(parsed_time),
            enabled,
        )

    @group.command(name="enable", description="Turn weekly bank interest on")
    async def enable(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, enabled=True)

    @group.command(
        name="disable", description="Pause weekly bank interest without deleting settings"
    )
    async def disable(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, enabled=False)

    async def _toggle(self, interaction: discord.Interaction, *, enabled: bool) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return
        assert interaction.guild_id is not None
        now = datetime.now(UTC)

        async with self.bot.database.sessions.begin() as session:
            policy = await interest_db.set_enabled(session, interaction.guild_id, enabled, now=now)
        if policy is None:
            await interaction.response.send_message(
                "No interest policy is configured yet. Use `/interest set` first.",
                ephemeral=True,
            )
            return

        if enabled:
            next_run = next_period_start_utc(
                now,
                weekday=policy.weekday,
                local_time=policy.local_time,
                timezone_name=settings.timezone,
            )
            await interaction.response.send_message(
                f"Bank interest **enabled** ({format_interest_rate(policy.rate)}). "
                f"Next payout: {relative_timestamp(next_run)}.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "Bank interest **disabled**. Your rate and schedule are kept.",
                ephemeral=True,
            )

    @group.command(name="show", description="Show bank interest settings and recent payouts")
    async def show(self, interaction: discord.Interaction) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions() as session:
            policy = await interest_db.get_policy(session, interaction.guild_id)
            if policy is None:
                await interaction.response.send_message(
                    "No bank interest policy is configured yet. Use `/interest set` to create one.",
                    ephemeral=True,
                )
                return
            accounts_est, total_est = await interest_db.preview_interest(
                session, interaction.guild_id, rate=policy.rate
            )
            runs = await interest_db.recent_runs(session, interaction.guild_id, limit=3)

        style = CurrencyStyle.from_settings(settings)
        now = datetime.now(UTC)
        next_run = next_period_start_utc(
            now,
            weekday=policy.weekday,
            local_time=policy.local_time,
            timezone_name=settings.timezone,
        )
        embed = discord.Embed(title="Bank interest settings", color=discord.Color.blurple())
        embed.add_field(name="Rate", value=format_interest_rate(policy.rate), inline=True)
        embed.add_field(
            name="Schedule",
            value=f"{weekday_name(policy.weekday)} at {format_local_time(policy.local_time)} "
            f"({settings.timezone})",
            inline=True,
        )
        embed.add_field(
            name="Status", value="Enabled" if policy.enabled else "Disabled", inline=True
        )
        if policy.enabled:
            embed.add_field(name="Next payout", value=relative_timestamp(next_run), inline=True)
        embed.add_field(
            name="Current-balance estimate",
            value=f"{accounts_est:,} account(s) · {format_money(total_est, style)}",
            inline=False,
        )
        if runs:
            run_lines = [
                f"{relative_timestamp(r.period_start_utc)} — {r.accounts_paid:,} account(s), "
                f"{format_money(r.total_paid, style)}"
                for r in runs
            ]
            embed.add_field(name="Recent payouts", value="\n".join(run_lines), inline=False)
        else:
            embed.add_field(name="Recent payouts", value="None yet.", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # --- Background scheduler ------------------------------------------------

    @tasks.loop(minutes=POLL_MINUTES)
    async def check_due_interest(self) -> None:
        await self.process_due_guilds(datetime.now(UTC))

    @check_due_interest.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def process_due_guilds(self, now_utc: datetime) -> int:
        """Pay every enabled guild whose most recent weekly period is due.

        Returns the number of guilds actually paid during this tick (useful for
        tests and observability).
        """
        try:
            async with self.bot.database.sessions() as session:
                entries = await interest_db.list_enabled_policies(session)
        except Exception:
            LOGGER.exception("Could not check enabled interest policies")
            return 0

        paid_guilds = 0
        for policy, settings in entries:
            try:
                period_start = most_recent_period_start_utc(
                    now_utc,
                    weekday=policy.weekday,
                    local_time=policy.local_time,
                    timezone_name=settings.timezone,
                )
                if not is_period_due(
                    period_start_utc=period_start,
                    policy_updated_at=policy.updated_at,
                    enabled=policy.enabled,
                    rate=policy.rate,
                ):
                    continue

                async with self.bot.database.sessions.begin() as session:
                    run = await interest_db.execute_interest_run(
                        session,
                        policy.guild_id,
                        period_start_utc=period_start,
                        rate=policy.rate,
                        now=now_utc,
                    )
                if run is not None:
                    paid_guilds += 1
                    LOGGER.info(
                        "interest_paid guild=%s period=%s accounts=%s total=%s rate=%s",
                        policy.guild_id,
                        period_start.isoformat(),
                        run.accounts_paid,
                        run.total_paid,
                        policy.rate,
                    )
            except Exception:
                LOGGER.exception("Failed to process interest for guild %s", policy.guild_id)
        return paid_guilds


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(InterestCog(bot))  # type: ignore[arg-type]
