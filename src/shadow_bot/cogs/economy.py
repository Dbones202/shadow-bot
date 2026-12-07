"""Member-facing economy commands: `/balance`, `/deposit`, `/withdraw`, `/pay`, `/history`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import economy
from shadow_bot.db import history as history_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.amounts import AmountError, CurrencyStyle, format_money, parse_amount
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.banking import BankingError, spendable
from shadow_bot.domain.history import (
    PAGE_SIZE,
    PageWindow,
    categories_for_filter,
    compute_page,
    format_ledger_line,
)
from shadow_bot.domain.permissions import Capability

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

NOT_CONFIGURED = "This server has no economy yet. The server owner can create one with `/setup`."
DISABLED = "The economy is currently disabled on this server."

HISTORY_CATEGORY_CHOICES = [
    app_commands.Choice(name="All", value="all"),
    app_commands.Choice(name="Banking (deposit, withdraw, pay)", value="banking"),
    app_commands.Choice(name="Income (role income, interest)", value="income"),
    app_commands.Choice(name="Activities (work, crime, steal, slut)", value="activities"),
    app_commands.Choice(name="Games (entry, refund, prize)", value="games"),
    app_commands.Choice(name="Store purchases", value="store"),
    app_commands.Choice(name="Admin adjustments", value="admin"),
]


class HistoryPagerView(discord.ui.View):
    """Prev/Next pager for `/history`, locked to the user who ran the command."""

    def __init__(
        self,
        cog: EconomyCog,
        *,
        viewer_id: int,
        guild_id: int,
        target_id: int,
        target_name: str,
        category_filter: str | None,
        category_label: str | None,
        style: CurrencyStyle,
        window: PageWindow,
    ) -> None:
        super().__init__(timeout=180)
        self._cog = cog
        self._viewer_id = viewer_id
        self._guild_id = guild_id
        self._target_id = target_id
        self._target_name = target_name
        self._category_filter = category_filter
        self._category_label = category_label
        self._style = style
        self._page = window.page
        self._sync_buttons(window)

    def _sync_buttons(self, window: PageWindow) -> None:
        self.prev_button.disabled = not window.has_prev
        self.next_button.disabled = not window.has_next

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._viewer_id:
            await interaction.response.send_message(
                "Run `/history` yourself to browse transactions.", ephemeral=True
            )
            return False
        if self._target_id != self._viewer_id:
            standing, _grant = await resolve_capability(
                self._cog.bot, interaction, Capability.VIEW_AUDIT
            )
            if standing is Authority.NONE:
                await interaction.response.send_message(
                    "You no longer have the **View audit information** capability.",
                    ephemeral=True,
                )
                return False
        return True

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        embed, window = await self._cog._build_history_embed(
            guild_id=self._guild_id,
            target_id=self._target_id,
            target_name=self._target_name,
            category_filter=self._category_filter,
            category_label=self._category_label,
            style=self._style,
            page=self._page + delta,
        )
        self._page = window.page
        self._sync_buttons(window)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[HistoryPagerView]
    ) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[HistoryPagerView]
    ) -> None:
        await self._turn(interaction, 1)


class EconomyCog(commands.Cog):
    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def _settings_or_reply(self, interaction: discord.Interaction) -> GuildSettings | None:
        """Return the guild's settings, or explain why the command cannot run.

        Both branches respond to the interaction, so callers only need to check
        for ``None`` and return.
        """
        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)

        if settings is None:
            await interaction.response.send_message(NOT_CONFIGURED, ephemeral=True)
            return None
        if not settings.economy_enabled:
            await interaction.response.send_message(DISABLED, ephemeral=True)
            return None
        return settings

    @app_commands.command(name="balance", description="Show cash and bank balances")
    @app_commands.describe(member="Whose balance to show. Defaults to you.")
    @app_commands.guild_only()
    async def balance(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return

        target = member or interaction.user
        if isinstance(target, discord.Member) and target.bot:
            await interaction.response.send_message("Bots do not hold accounts.", ephemeral=True)
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            account = await economy.get_or_create_account(session, interaction.guild_id, target.id)
            cash, bank = account.cash, account.bank

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(
            title=f"{target.display_name}'s balance", color=discord.Color.blurple()
        )
        embed.add_field(name="Cash", value=format_money(cash, style), inline=True)
        embed.add_field(name="Bank", value=format_money(bank, style), inline=True)
        embed.add_field(name="Total", value=format_money(cash + bank, style), inline=False)
        if cash < 0 or bank < 0:
            embed.set_footer(text="Negative balances come from fines and must be paid off.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="deposit", description="Move cash into your bank")
    @app_commands.describe(amount="An amount, or `all` / `half`")
    @app_commands.guild_only()
    async def deposit(self, interaction: discord.Interaction, amount: str) -> None:
        await self._move(interaction, amount, action="deposit")

    @app_commands.command(name="withdraw", description="Move banked funds into cash")
    @app_commands.describe(amount="An amount, or `all` / `half`")
    @app_commands.guild_only()
    async def withdraw(self, interaction: discord.Interaction, amount: str) -> None:
        await self._move(interaction, amount, action="withdraw")

    async def _move(
        self, interaction: discord.Interaction, raw_amount: str, *, action: str
    ) -> None:
        """Shared body for deposit and withdraw — they differ only in direction."""
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return

        assert interaction.guild_id is not None
        guild_id, user_id = interaction.guild_id, interaction.user.id
        style = CurrencyStyle.from_settings(settings)

        async with self.bot.database.sessions.begin() as session:
            account = await economy.get_or_create_account(session, guild_id, user_id, lock=True)
            source = account.cash if action == "deposit" else account.bank

            try:
                amount = parse_amount(raw_amount, available=spendable(source), what=action)
            except AmountError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

            try:
                if action == "deposit":
                    await economy.deposit(session, guild_id, user_id, amount)
                else:
                    await economy.withdraw(session, guild_id, user_id, amount)
            except BankingError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

            cash, bank = account.cash, account.bank

        verb = "Deposited" if action == "deposit" else "Withdrew"
        embed = discord.Embed(
            title=f"{verb} {format_money(amount, style)}",
            color=discord.Color.green(),
        )
        embed.add_field(name="Cash", value=format_money(cash, style), inline=True)
        embed.add_field(name="Bank", value=format_money(bank, style), inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="pay", description="Send cash to another member")
    @app_commands.describe(member="Who to pay", amount="An amount, or `all` / `half`")
    @app_commands.guild_only()
    async def pay(
        self, interaction: discord.Interaction, member: discord.Member, amount: str
    ) -> None:
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return

        if member.bot:
            await interaction.response.send_message("Bots do not hold accounts.", ephemeral=True)
            return
        if member.id == interaction.user.id:
            await interaction.response.send_message(
                "Paying yourself would not achieve much.", ephemeral=True
            )
            return

        assert interaction.guild_id is not None
        guild_id = interaction.guild_id
        style = CurrencyStyle.from_settings(settings)

        async with self.bot.database.sessions.begin() as session:
            sender = await economy.get_or_create_account(
                session, guild_id, interaction.user.id, lock=True
            )
            try:
                value = parse_amount(amount, available=spendable(sender.cash), what="send")
            except AmountError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

            try:
                sender_account, _ = await economy.pay(
                    session, guild_id, interaction.user.id, member.id, value
                )
            except (BankingError, ValueError) as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

            remaining = sender_account.cash

        embed = discord.Embed(
            description=f"{interaction.user.mention} paid {member.mention} "
            f"**{format_money(value, style)}**",
            color=discord.Color.green(),
        )
        embed.set_footer(text=f"Your cash: {format_money(remaining, style)}")
        # Public on purpose: the recipient should see it, and a visible transfer
        # log is part of how a server economy stays honest.
        await interaction.response.send_message(embed=embed)
        LOGGER.info(
            "pay guild=%s from=%s to=%s amount=%s",
            guild_id,
            interaction.user.id,
            member.id,
            value,
        )

    async def _build_history_embed(
        self,
        *,
        guild_id: int,
        target_id: int,
        target_name: str,
        category_filter: str | None,
        category_label: str | None,
        style: CurrencyStyle,
        page: int,
    ) -> tuple[discord.Embed, PageWindow]:
        categories = categories_for_filter(category_filter)
        requested_page = max(1, page)
        offset = (requested_page - 1) * PAGE_SIZE
        async with self.bot.database.sessions() as session:
            rows, total = await history_db.list_member_history(
                session,
                guild_id,
                target_id,
                categories=categories,
                limit=PAGE_SIZE,
                offset=offset,
            )
            window = compute_page(requested_page, total, page_size=PAGE_SIZE)
            if total > 0 and window.page != requested_page:
                rows, total = await history_db.list_member_history(
                    session,
                    guild_id,
                    target_id,
                    categories=categories,
                    limit=window.limit,
                    offset=window.offset,
                )

        title = f"{target_name}'s transaction history"
        if category_label:
            title += f" — {category_label}"

        if not rows:
            description = (
                "No matching transactions found."
                if category_filter and category_filter != "all"
                else "No transactions recorded yet."
            )
        else:
            description = "\n".join(format_ledger_line(row, style) for row in rows)

        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        entry_word = "entry" if total == 1 else "entries"
        embed.set_footer(
            text=f"Page {window.page} of {window.total_pages} · {total:,} {entry_word}"
        )
        return embed, window

    @app_commands.command(name="history", description="View recent currency transactions")
    @app_commands.describe(
        member="Whose history to view (defaults to you; admins can view other members)",
        category="Filter by transaction category",
        page="Page number (10 entries per page)",
    )
    @app_commands.choices(category=HISTORY_CATEGORY_CHOICES)
    @app_commands.guild_only()
    async def history(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        category: app_commands.Choice[str] | None = None,
        page: app_commands.Range[int, 1] = 1,
    ) -> None:
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return

        target = member or interaction.user
        if isinstance(target, discord.Member) and target.bot:
            await interaction.response.send_message("Bots do not hold accounts.", ephemeral=True)
            return

        if target.id != interaction.user.id:
            standing, _grant = await resolve_capability(
                self.bot, interaction, Capability.VIEW_AUDIT
            )
            if standing is Authority.NONE:
                await interaction.response.send_message(
                    "You can only view your own transaction history. "
                    "Holders of **View audit information** can inspect other members.",
                    ephemeral=True,
                )
                return

        assert interaction.guild_id is not None
        style = CurrencyStyle.from_settings(settings)
        category_value = category.value if category else None
        category_label = (
            category.name.split(" (", 1)[0] if category and category.value != "all" else None
        )
        embed, window = await self._build_history_embed(
            guild_id=interaction.guild_id,
            target_id=target.id,
            target_name=target.display_name,
            category_filter=category_value,
            category_label=category_label,
            style=style,
            page=page,
        )
        if window.total_pages > 1:
            view = HistoryPagerView(
                self,
                viewer_id=interaction.user.id,
                guild_id=interaction.guild_id,
                target_id=target.id,
                target_name=target.display_name,
                category_filter=category_value,
                category_label=category_label,
                style=style,
                window=window,
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EconomyCog(bot))  # type: ignore[arg-type]
