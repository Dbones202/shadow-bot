"""Administrative currency commands: `/economy add|remove|reset|audit`.

Access is gated per subcommand by delegated role capabilities (`create_currency`,
`remove_currency`, `reset_accounts`, `view_audit`). The guild owner and
application owners always hold unlimited access; delegated role grants enforce
optional per-action and local-calendar-day limits and audit rejected attempts.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import economy
from shadow_bot.db import history as history_db
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.amounts import MAX_AMOUNT, AmountError, CurrencyStyle, format_money
from shadow_bot.domain.amounts import parse_amount as parse
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.banking import BankingError
from shadow_bot.domain.history import PAGE_SIZE, PageWindow, compute_page, format_audit_line
from shadow_bot.domain.permissions import (
    CAPABILITY_LABELS,
    Capability,
    EffectiveGrant,
    local_calendar_date,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

DESTINATIONS = [
    app_commands.Choice(name="cash", value="cash"),
    app_commands.Choice(name="bank", value="bank"),
]

AUDIT_EVENT_CHOICES = [
    app_commands.Choice(name="All events", value="all"),
    app_commands.Choice(name="Currency created", value="currency_created"),
    app_commands.Choice(name="Currency removed", value="currency_removed"),
    app_commands.Choice(name="Account reset", value="account_reset"),
    app_commands.Choice(name="Permission granted", value="permission_granted"),
    app_commands.Choice(name="Permission revoked", value="permission_revoked"),
    app_commands.Choice(name="Bank interest paid", value="interest_paid"),
    app_commands.Choice(name="Game complete", value="game_complete"),
    app_commands.Choice(name="Game cancelled", value="game_cancelled"),
]


class AuditPagerView(discord.ui.View):
    """Prev/Next pager for `/economy audit`, locked to the invoking viewer."""

    def __init__(
        self,
        cog: AdminEconomyCog,
        *,
        viewer_id: int,
        guild_id: int,
        subject_id: int | None,
        subject_name: str | None,
        event_type: str | None,
        event_label: str | None,
        style: CurrencyStyle,
        window: PageWindow,
    ) -> None:
        super().__init__(timeout=180)
        self._cog = cog
        self._viewer_id = viewer_id
        self._guild_id = guild_id
        self._subject_id = subject_id
        self._subject_name = subject_name
        self._event_type = event_type
        self._event_label = event_label
        self._style = style
        self._page = window.page
        self._sync_buttons(window)

    def _sync_buttons(self, window: PageWindow) -> None:
        self.prev_button.disabled = not window.has_prev
        self.next_button.disabled = not window.has_next

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._viewer_id:
            await interaction.response.send_message(
                "Run `/economy audit` yourself to browse audit events.", ephemeral=True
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
        embed, window = await self._cog._build_audit_embed(
            guild_id=self._guild_id,
            subject_id=self._subject_id,
            subject_name=self._subject_name,
            event_type=self._event_type,
            event_label=self._event_label,
            style=self._style,
            page=self._page + delta,
        )
        self._page = window.page
        self._sync_buttons(window)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[AuditPagerView]
    ) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[AuditPagerView]
    ) -> None:
        await self._turn(interaction, 1)


class AdminEconomyCog(commands.Cog):
    """Grouped under `/economy` so member commands stay at the top level."""

    group = app_commands.Group(
        name="economy",
        description="Tools for managing currency, resets, and audit logs",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def _authorise(
        self, interaction: discord.Interaction, capability: Capability
    ) -> tuple[GuildSettings, Authority, EffectiveGrant] | None:
        """Check standing/capability and guild setup, replying if either fails."""
        assert interaction.guild_id is not None

        standing, grant = await resolve_capability(self.bot, interaction, capability)
        if standing is Authority.NONE:
            await interaction.response.send_message(
                f"You need the **{CAPABILITY_LABELS[capability]}** capability "
                "(or be the server owner) for this command.",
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
        return settings, standing, grant

    @staticmethod
    def _reject_bot(member: discord.Member) -> str | None:
        return "Bots do not hold accounts." if member.bot else None

    @group.command(name="add", description="Create currency into a member's balance")
    @app_commands.describe(
        member="Who receives it",
        amount="How much to create",
        destination="Cash or bank. Defaults to cash.",
    )
    @app_commands.choices(destination=DESTINATIONS)
    async def add(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: str,
        destination: app_commands.Choice[str] | None = None,
    ) -> None:
        authorised = await self._authorise(interaction, Capability.CREATE_CURRENCY)
        if authorised is None:
            return
        settings, standing, grant = authorised

        if problem := self._reject_bot(member):
            await interaction.response.send_message(problem, ephemeral=True)
            return

        try:
            value = parse(amount, available=MAX_AMOUNT, what="create")
        except AmountError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        where = destination.value if destination else "cash"
        assert interaction.guild_id is not None
        today = local_calendar_date(datetime.now(UTC), settings.timezone)
        denied_reason: str | None = None

        try:
            async with self.bot.database.sessions.begin() as session:
                if standing is Authority.DELEGATED:
                    limit_check = await permissions_db.consume_capability_usage(
                        session,
                        interaction.guild_id,
                        user_id=interaction.user.id,
                        capability=Capability.CREATE_CURRENCY,
                        amount=value,
                        grant=grant,
                        usage_date=today,
                    )
                    if not limit_check.allowed:
                        denied_reason = limit_check.reason or "Limit exceeded."
                        await permissions_db.record_denied_audit(
                            session,
                            interaction.guild_id,
                            event_type="currency_created",
                            actor_id=interaction.user.id,
                            target_id=member.id,
                            capability=Capability.CREATE_CURRENCY,
                            amount=value,
                            reason=denied_reason,
                            authority=standing.value,
                            extra={"destination": where},
                        )

                if denied_reason is None:
                    account = await economy.grant_currency(
                        session,
                        interaction.guild_id,
                        actor_id=interaction.user.id,
                        target_id=member.id,
                        amount=value,
                        destination=where,
                        authority=standing.value,
                    )
                    cash, bank = account.cash, account.bank
        except BankingError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if denied_reason is not None:
            await interaction.response.send_message(denied_reason, ephemeral=True)
            return

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(
            title="Currency created",
            description=f"Added **{format_money(value, style)}** to {member.mention}'s {where}.",
            color=discord.Color.green(),
        )
        embed.add_field(name="Cash", value=format_money(cash, style), inline=True)
        embed.add_field(name="Bank", value=format_money(bank, style), inline=True)
        await interaction.response.send_message(embed=embed)
        LOGGER.info(
            "currency_created guild=%s actor=%s target=%s amount=%s dest=%s authority=%s",
            interaction.guild_id,
            interaction.user.id,
            member.id,
            value,
            where,
            standing.value,
        )

    @group.command(name="remove", description="Remove currency from a member's balance")
    @app_commands.describe(
        member="Whose balance to reduce",
        amount="How much to remove",
        source="Cash or bank. Defaults to cash.",
    )
    @app_commands.choices(source=DESTINATIONS)
    async def remove(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: str,
        source: app_commands.Choice[str] | None = None,
    ) -> None:
        authorised = await self._authorise(interaction, Capability.REMOVE_CURRENCY)
        if authorised is None:
            return
        settings, standing, grant = authorised

        if problem := self._reject_bot(member):
            await interaction.response.send_message(problem, ephemeral=True)
            return

        try:
            value = parse(amount, available=MAX_AMOUNT, what="remove")
        except AmountError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        where = source.value if source else "cash"
        floor = settings.cash_floor if where == "cash" else settings.bank_floor
        assert interaction.guild_id is not None
        today = local_calendar_date(datetime.now(UTC), settings.timezone)
        denied_reason: str | None = None

        try:
            async with self.bot.database.sessions.begin() as session:
                if standing is Authority.DELEGATED:
                    limit_check = await permissions_db.consume_capability_usage(
                        session,
                        interaction.guild_id,
                        user_id=interaction.user.id,
                        capability=Capability.REMOVE_CURRENCY,
                        amount=value,
                        grant=grant,
                        usage_date=today,
                    )
                    if not limit_check.allowed:
                        denied_reason = limit_check.reason or "Limit exceeded."
                        await permissions_db.record_denied_audit(
                            session,
                            interaction.guild_id,
                            event_type="currency_removed",
                            actor_id=interaction.user.id,
                            target_id=member.id,
                            capability=Capability.REMOVE_CURRENCY,
                            amount=value,
                            reason=denied_reason,
                            authority=standing.value,
                            extra={"source": where},
                        )

                if denied_reason is None:
                    account, removed, uncollected = await economy.remove_currency(
                        session,
                        interaction.guild_id,
                        actor_id=interaction.user.id,
                        target_id=member.id,
                        amount=value,
                        source=where,
                        floor=floor,
                        authority=standing.value,
                    )
                    cash, bank = account.cash, account.bank
        except BankingError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if denied_reason is not None:
            await interaction.response.send_message(denied_reason, ephemeral=True)
            return

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(
            title="Currency removed",
            description=f"Removed **{format_money(removed, style)}** from "
            f"{member.mention}'s {where}.",
            color=discord.Color.orange() if uncollected else discord.Color.green(),
        )
        if uncollected:
            embed.add_field(
                name="Could not remove",
                value=f"{format_money(uncollected, style)} — the {where} floor "
                f"({format_money(floor, style)}) was reached.",
                inline=False,
            )
        embed.add_field(name="Cash", value=format_money(cash, style), inline=True)
        embed.add_field(name="Bank", value=format_money(bank, style), inline=True)
        await interaction.response.send_message(embed=embed)
        LOGGER.info(
            "currency_removed guild=%s actor=%s target=%s removed=%s uncollected=%s "
            "source=%s authority=%s",
            interaction.guild_id,
            interaction.user.id,
            member.id,
            removed,
            uncollected,
            where,
            standing.value,
        )

    @group.command(name="reset", description="Reset a member's cash and bank balances to zero")
    @app_commands.describe(member="Whose balances to reset to zero")
    async def reset(self, interaction: discord.Interaction, member: discord.Member) -> None:
        authorised = await self._authorise(interaction, Capability.RESET_ACCOUNTS)
        if authorised is None:
            return
        settings, standing, _grant = authorised

        if problem := self._reject_bot(member):
            await interaction.response.send_message(problem, ephemeral=True)
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            _account, prev_cash, prev_bank = await economy.reset_account(
                session,
                interaction.guild_id,
                actor_id=interaction.user.id,
                target_id=member.id,
                authority=standing.value,
            )

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(
            title="Account reset",
            description=f"Reset {member.mention}'s balances to zero.",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Previous cash", value=format_money(prev_cash, style), inline=True)
        embed.add_field(name="Previous bank", value=format_money(prev_bank, style), inline=True)
        await interaction.response.send_message(embed=embed)
        LOGGER.info(
            "account_reset guild=%s actor=%s target=%s prev_cash=%s prev_bank=%s authority=%s",
            interaction.guild_id,
            interaction.user.id,
            member.id,
            prev_cash,
            prev_bank,
            standing.value,
        )

    async def _build_audit_embed(
        self,
        *,
        guild_id: int,
        subject_id: int | None,
        subject_name: str | None,
        event_type: str | None,
        event_label: str | None,
        style: CurrencyStyle,
        page: int,
    ) -> tuple[discord.Embed, PageWindow]:
        requested_page = max(1, page)
        offset = (requested_page - 1) * PAGE_SIZE
        async with self.bot.database.sessions() as session:
            rows, total = await history_db.list_audit_events(
                session,
                guild_id,
                subject_user_id=subject_id,
                event_type=event_type,
                limit=PAGE_SIZE,
                offset=offset,
            )
            window = compute_page(requested_page, total, page_size=PAGE_SIZE)
            if total > 0 and window.page != requested_page:
                rows, total = await history_db.list_audit_events(
                    session,
                    guild_id,
                    subject_user_id=subject_id,
                    event_type=event_type,
                    limit=window.limit,
                    offset=window.offset,
                )

        title_parts = ["Economy audit log"]
        if subject_name:
            title_parts.append(subject_name)
        if event_label:
            title_parts.append(event_label)
        title = " — ".join(title_parts)

        if not rows:
            description = (
                "No matching audit events found."
                if subject_id is not None or event_type
                else "No audit events recorded yet."
            )
        else:
            description = "\n".join(format_audit_line(row, style) for row in rows)

        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        event_word = "event" if total == 1 else "events"
        embed.set_footer(
            text=f"Page {window.page} of {window.total_pages} · {total:,} {event_word}"
        )
        return embed, window

    @group.command(name="audit", description="View the server's economy audit log")
    @app_commands.describe(
        member="Filter by the affected member",
        event_type="Filter by audit event type",
        page="Page number (10 events per page)",
    )
    @app_commands.choices(event_type=AUDIT_EVENT_CHOICES)
    async def audit(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        event_type: app_commands.Choice[str] | None = None,
        page: app_commands.Range[int, 1] = 1,
    ) -> None:
        authorised = await self._authorise(interaction, Capability.VIEW_AUDIT)
        if authorised is None:
            return
        settings, _standing, _grant = authorised

        if member is not None and (problem := self._reject_bot(member)):
            await interaction.response.send_message(problem, ephemeral=True)
            return

        assert interaction.guild_id is not None
        style = CurrencyStyle.from_settings(settings)
        event_value = event_type.value if event_type and event_type.value != "all" else None
        event_label = event_type.name if event_type and event_type.value != "all" else None
        subject_id = member.id if member else None
        subject_name = member.display_name if member else None

        embed, window = await self._build_audit_embed(
            guild_id=interaction.guild_id,
            subject_id=subject_id,
            subject_name=subject_name,
            event_type=event_value,
            event_label=event_label,
            style=style,
            page=page,
        )
        if window.total_pages > 1:
            view = AuditPagerView(
                self,
                viewer_id=interaction.user.id,
                guild_id=interaction.guild_id,
                subject_id=subject_id,
                subject_name=subject_name,
                event_type=event_value,
                event_label=event_label,
                style=style,
                window=window,
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminEconomyCog(bot))  # type: ignore[arg-type]
