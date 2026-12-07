"""Casino-style European single-zero roulette command (`/roulette`)."""

from __future__ import annotations

import logging
import random
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.db import economy
from shadow_bot.db import roulette as roulette_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.amounts import AmountError, CurrencyStyle, format_money
from shadow_bot.domain.roulette import (
    BET_SUGGESTIONS,
    COLOR_EMOJI,
    WHEEL_SIZE,
    RouletteError,
    normalize_bet_token,
    parse_bet,
    parse_straight_number,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)
_RNG = random.SystemRandom()

NOT_CONFIGURED = "This server has no economy yet. The server owner can create one with `/setup`."
DISABLED = "The economy is currently disabled on this server."


class RouletteCog(commands.Cog):
    """Top-level `/roulette` command using each server's configured currency."""

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def _settings_or_reply(
        self, interaction: discord.Interaction, *, deferred: bool = False
    ) -> GuildSettings | None:
        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)
        send = interaction.followup.send if deferred else interaction.response.send_message
        if settings is None:
            await send(NOT_CONFIGURED, ephemeral=True)
            return None
        if not settings.economy_enabled:
            await send(DISABLED, ephemeral=True)
            return None
        return settings

    async def _bet_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        needle = normalize_bet_token(current)
        choices: list[app_commands.Choice[str]] = [
            app_commands.Choice(name=label, value=val)
            for label, val in BET_SUGGESTIONS
            if not needle or needle in normalize_bet_token(label) or needle in val
        ]
        num = parse_straight_number(needle)
        if num is not None and num >= 1:
            choices.insert(0, app_commands.Choice(name=f"Number {num} (35:1)", value=str(num)))
        return choices[:25]

    @app_commands.command(name="roulette", description="Spin the roulette wheel for your cash")
    @app_commands.describe(
        amount="How much cash to wager (e.g. `250`, `2.5k`, `half`, `all`)",
        bet="red, black, odd, even, 1-18, 19-36, 1st12, 2nd12, 3rd12, or a number 0–36",
    )
    @app_commands.autocomplete(bet=_bet_autocomplete)
    @app_commands.guild_only()
    async def roulette(self, interaction: discord.Interaction, amount: str, bet: str) -> None:
        try:
            parsed_bet = parse_bet(bet)
        except RouletteError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        # Defer before DB locking/writes so a slow lock never drops a committed wager.
        await interaction.response.defer()
        settings = await self._settings_or_reply(interaction, deferred=True)
        if settings is None:
            return

        assert interaction.guild_id is not None
        roll = _RNG.randrange(0, WHEEL_SIZE)
        try:
            async with self.bot.database.sessions.begin() as session:
                _account, result = await roulette_db.spin_roulette(
                    session,
                    interaction.guild_id,
                    interaction.user.id,
                    raw_amount=amount,
                    bet=parsed_bet,
                    roll=roll,
                )
        except (AmountError, RouletteError) as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        style = CurrencyStyle.from_settings(settings)
        emoji = COLOR_EMOJI[result.color]
        outcome_line = (
            f"You won **+{format_money(result.net_delta, style)}** "
            f"({result.bet.payout_multiplier}:1)!"
            if result.won
            else f"You lost **-{format_money(result.wager, style)}**."
        )
        embed = discord.Embed(
            title=f"Roulette — {emoji} {result.pocket} ({result.color.value.title()})",
            description=outcome_line,
            color=discord.Color.green() if result.won else discord.Color.red(),
        )
        embed.add_field(name="Bet", value=result.bet.label, inline=True)
        embed.add_field(name="Wager", value=format_money(result.wager, style), inline=True)
        embed.add_field(name="Cash", value=format_money(result.new_cash, style), inline=True)
        await interaction.followup.send(embed=embed)
        LOGGER.info(
            "roulette_spin guild=%s user=%s bet=%s wager=%s pocket=%s won=%s delta=%s",
            interaction.guild_id,
            interaction.user.id,
            result.bet.label,
            result.wager,
            result.pocket,
            result.won,
            result.net_delta,
        )


async def setup(bot: EconomyBot) -> None:
    await bot.add_cog(RouletteCog(bot))
