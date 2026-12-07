"""Party games: Never Have I Ever (`/nhie`) and Truth or Dare (`/truthordare`).

Uses shipped prompt libraries (`data/narration/nhie.md` and `truthordare.md`),
optionally overlaid by `EVENTS_DIR` and per-guild `/flavor` custom lines.
Spicy prompts are strictly restricted to age-restricted (NSFW) channels.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.db import narration as narration_db
from shadow_bot.domain.narration import NarrationLibrary
from shadow_bot.domain.party_games import (
    NHIE_CATEGORY,
    TOD_CATEGORY,
    NhieVoteState,
    PartyGameError,
    PartyPromptDeck,
    Rating,
    TodChoice,
    load_party_prompts,
    nhie_outcomes,
    tod_outcome,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

MAX_EMBED_DESCRIPTION = 4000

RATING_CHOICES = [
    app_commands.Choice(name="Mild (SFW)", value=Rating.MILD.value),
    app_commands.Choice(name="Spicy (NSFW channel only)", value=Rating.SPICY.value),
    app_commands.Choice(name="Any (includes spicy in NSFW channels)", value=Rating.ANY.value),
]

TOD_CHOICES = [
    app_commands.Choice(name="Truth", value=TodChoice.TRUTH.value),
    app_commands.Choice(name="Dare", value=TodChoice.DARE.value),
    app_commands.Choice(name="Random", value=TodChoice.RANDOM.value),
]


def is_nsfw_channel(channel: object) -> bool:
    """Return True if ``channel`` (or a thread's parent channel) is marked NSFW."""
    if channel is None:
        return False
    checker = getattr(channel, "is_nsfw", None)
    if callable(checker):
        with contextlib.suppress(Exception):
            if bool(checker()):
                return True
    parent = getattr(channel, "parent", None)
    parent_checker = getattr(parent, "is_nsfw", None) if parent is not None else None
    if callable(parent_checker):
        with contextlib.suppress(Exception):
            return bool(parent_checker())
    return False


def _clamp_text(text: str, limit: int = MAX_EMBED_DESCRIPTION) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _contains_spicy(outcomes: tuple[str, ...]) -> bool:
    return any("spicy" in outcome for outcome in outcomes)


def _nhie_embed(prompt: str, rating: Rating, state: NhieVoteState) -> discord.Embed:
    body = _clamp_text(f"**{prompt}**")
    embed = discord.Embed(
        title="Never Have I Ever...",
        description=body,
        color=discord.Color.magenta() if rating is Rating.SPICY else discord.Color.teal(),
    )
    embed.add_field(
        name=f"I Have ({len(state.have_ids)})",
        value=state.format_voters(state.have_ids),
        inline=True,
    )
    embed.add_field(
        name=f"Never ({len(state.never_ids)})",
        value=state.format_voters(state.never_ids),
        inline=True,
    )
    embed.set_footer(text=f"Rating: {rating.value} · Click a button to vote or draw another prompt")
    return embed


def _tod_prompt_embed(
    *,
    kind: str,
    prompt: str,
    rating: Rating,
    target_mention: str,
    status: str | None = None,
) -> discord.Embed:
    is_truth = kind == "truth"
    title = "Truth 🤔" if is_truth else "Dare 🔥"
    color = discord.Color.blurple() if is_truth else discord.Color.orange()
    body = _clamp_text(f"For {target_mention}:\n\n**{prompt}**")
    embed = discord.Embed(title=title, description=body, color=color)
    if status:
        embed.add_field(name="Status", value=status, inline=False)
    embed.set_footer(text=f"Rating: {rating.value}")
    return embed


class _ExpiringView(discord.ui.View):
    """Base view that disables its controls on timeout so expired cards stay honest."""

    def __init__(self, *, timeout: float = 300) -> None:
        super().__init__(timeout=timeout)
        self.message: discord.Message | None = None

    async def attach_message(self, interaction: discord.Interaction) -> None:
        try:
            self.message = await interaction.original_response()
        except Exception:
            self.message = None

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            with contextlib.suppress(Exception):
                await self.message.edit(view=self)


class NhieView(_ExpiringView):
    """Interactive voting and next-prompt controls for one Never Have I Ever card."""

    def __init__(
        self,
        cog: PartyGamesCog,
        *,
        guild_id: int,
        rating: Rating,
        prompt: str,
        includes_spicy: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self._cog = cog
        self._guild_id = guild_id
        self._rating = rating
        self._prompt = prompt
        self._includes_spicy = includes_spicy
        self._lock = asyncio.Lock()
        self.state = NhieVoteState()

    async def _cast(self, interaction: discord.Interaction, *, had: bool) -> None:
        async with self._lock:
            if self._includes_spicy and not is_nsfw_channel(interaction.channel):
                await interaction.response.send_message(
                    "This channel is no longer age-restricted (NSFW), so this spicy card is "
                    "locked.",
                    ephemeral=True,
                )
                return
            self.state.vote(interaction.user.id, had=had)
            embed = _nhie_embed(self._prompt, self._rating, self.state)
            await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="I Have", emoji="✋", style=discord.ButtonStyle.danger)
    async def i_have(
        self, interaction: discord.Interaction, button: discord.ui.Button[NhieView]
    ) -> None:
        await self._cast(interaction, had=True)

    @discord.ui.button(label="Never", emoji="😇", style=discord.ButtonStyle.success)
    async def never(
        self, interaction: discord.Interaction, button: discord.ui.Button[NhieView]
    ) -> None:
        await self._cast(interaction, had=False)

    @discord.ui.button(label="Next Prompt", emoji="🎲", style=discord.ButtonStyle.secondary)
    async def next_prompt(
        self, interaction: discord.Interaction, button: discord.ui.Button[NhieView]
    ) -> None:
        nsfw = is_nsfw_channel(interaction.channel)
        try:
            outcomes = nhie_outcomes(self._rating, channel_is_nsfw=nsfw)
        except PartyGameError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        prompt = await self._cog._draw_prompt(self._guild_id, NHIE_CATEGORY, outcomes)
        # Revalidate channel NSFW status after the DB await so a mid-draw flip never leaks spicy.
        if _contains_spicy(outcomes) and not is_nsfw_channel(interaction.channel):
            await interaction.response.send_message(
                "This channel is no longer age-restricted (NSFW) — spicy prompts cannot be posted.",
                ephemeral=True,
            )
            return

        new_view = NhieView(
            self._cog,
            guild_id=self._guild_id,
            rating=self._rating,
            prompt=prompt,
            includes_spicy=_contains_spicy(outcomes),
        )
        await interaction.response.send_message(
            embed=_nhie_embed(prompt, self._rating, new_view.state),
            view=new_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await new_view.attach_message(interaction)


class TodPickerView(_ExpiringView):
    """Lets the targeted player choose Truth, Dare, or Random."""

    def __init__(
        self,
        cog: PartyGamesCog,
        *,
        guild_id: int,
        target: discord.abc.User,
        rating: Rating,
    ) -> None:
        super().__init__(timeout=300)
        self._cog = cog
        self._guild_id = guild_id
        self._target = target
        self._rating = rating
        self._lock = asyncio.Lock()
        self._picked = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._target.id:
            await interaction.response.send_message(
                f"Only {self._target.display_name} can pick for this turn.", ephemeral=True
            )
            return False
        return True

    async def _pick(self, interaction: discord.Interaction, choice: TodChoice) -> None:
        async with self._lock:
            if self._picked:
                await interaction.response.send_message(
                    "You already picked for this turn.", ephemeral=True
                )
                return

            nsfw = is_nsfw_channel(interaction.channel)
            try:
                kind, outcomes = tod_outcome(choice, self._rating, channel_is_nsfw=nsfw)
            except PartyGameError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

            prompt = await self._cog._draw_prompt(
                self._guild_id,
                TOD_CATEGORY,
                outcomes,
                values={"user": self._target.display_name},
            )
            if _contains_spicy(outcomes) and not is_nsfw_channel(interaction.channel):
                await interaction.response.send_message(
                    "This channel is no longer age-restricted (NSFW) — spicy prompts cannot be "
                    "posted.",
                    ephemeral=True,
                )
                return

            self._picked = True
            next_view = TodPromptView(
                self._cog,
                guild_id=self._guild_id,
                target=self._target,
                rating=self._rating,
                kind=kind,
                prompt=prompt,
                includes_spicy=_contains_spicy(outcomes),
            )
            next_view.message = self.message
            embed = _tod_prompt_embed(
                kind=kind,
                prompt=prompt,
                rating=self._rating,
                target_mention=self._target.mention,
            )
            await interaction.response.edit_message(embed=embed, view=next_view)

    @discord.ui.button(label="Truth", emoji="🤔", style=discord.ButtonStyle.primary)
    async def pick_truth(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPickerView]
    ) -> None:
        await self._pick(interaction, TodChoice.TRUTH)

    @discord.ui.button(label="Dare", emoji="🔥", style=discord.ButtonStyle.danger)
    async def pick_dare(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPickerView]
    ) -> None:
        await self._pick(interaction, TodChoice.DARE)

    @discord.ui.button(label="Random", emoji="🎲", style=discord.ButtonStyle.secondary)
    async def pick_random(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPickerView]
    ) -> None:
        await self._pick(interaction, TodChoice.RANDOM)


class TodPromptView(_ExpiringView):
    """Post-selection controls for a Truth or Dare turn."""

    def __init__(
        self,
        cog: PartyGamesCog,
        *,
        guild_id: int,
        target: discord.abc.User,
        rating: Rating,
        kind: str,
        prompt: str,
        includes_spicy: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self._cog = cog
        self._guild_id = guild_id
        self._target = target
        self._rating = rating
        self._kind = kind
        self._prompt = prompt
        self._includes_spicy = includes_spicy
        self._lock = asyncio.Lock()
        self._finished = False

    def _finish_buttons(self) -> None:
        self._finished = True
        self.mark_done.disabled = True
        self.mark_skip.disabled = True

    async def _complete_turn(
        self, interaction: discord.Interaction, *, status_prefix: str, verb: str
    ) -> None:
        if interaction.user.id != self._target.id:
            await interaction.response.send_message(
                f"Only {self._target.display_name} can {verb} this turn.", ephemeral=True
            )
            return
        async with self._lock:
            if self._finished:
                await interaction.response.send_message(
                    "This turn has already been resolved.", ephemeral=True
                )
                return
            if self._includes_spicy and not is_nsfw_channel(interaction.channel):
                await interaction.response.send_message(
                    "This channel is no longer age-restricted (NSFW), so this spicy card is "
                    "locked.",
                    ephemeral=True,
                )
                return
            self._finish_buttons()
            embed = _tod_prompt_embed(
                kind=self._kind,
                prompt=self._prompt,
                rating=self._rating,
                target_mention=self._target.mention,
                status=f"{status_prefix} {self._target.mention}",
            )
            await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Done", emoji="✅", style=discord.ButtonStyle.success)
    async def mark_done(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPromptView]
    ) -> None:
        await self._complete_turn(interaction, status_prefix="✅ Completed by", verb="mark done")

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def mark_skip(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPromptView]
    ) -> None:
        await self._complete_turn(interaction, status_prefix="⏭️ Skipped by", verb="skip")

    @discord.ui.button(label="New Turn", emoji="🎲", style=discord.ButtonStyle.primary)
    async def new_turn(
        self, interaction: discord.Interaction, button: discord.ui.Button[TodPromptView]
    ) -> None:
        nsfw = is_nsfw_channel(interaction.channel)
        if self._rating is Rating.SPICY and not nsfw:
            await interaction.response.send_message(
                "Spicy Truth or Dare can only be played in an age-restricted (NSFW) channel.",
                ephemeral=True,
            )
            return
        picker = TodPickerView(
            self._cog, guild_id=self._guild_id, target=interaction.user, rating=self._rating
        )
        embed = discord.Embed(
            title="Truth or Dare",
            description=f"{interaction.user.mention}, pick **Truth**, **Dare**, or **Random**!",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Rating: {self._rating.value}")
        await interaction.response.send_message(
            embed=embed,
            view=picker,
            allowed_mentions=discord.AllowedMentions(
                users=[interaction.user], roles=False, everyone=False
            ),
        )
        await picker.attach_message(interaction)


class PartyGamesCog(commands.Cog):
    """Top-level `/nhie` and `/truthordare` party game commands."""

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot
        self._decks: dict[int, PartyPromptDeck] = {}

    def _deck(self, guild_id: int) -> PartyPromptDeck:
        deck = self._decks.get(guild_id)
        if deck is None:
            deck = PartyPromptDeck()
            self._decks[guild_id] = deck
        return deck

    def _defaults(self) -> dict[tuple[str, str], list[str]]:
        cached = getattr(self.bot, "party_defaults", None)
        if cached:
            return cached
        loaded = load_party_prompts(None)
        self.bot.party_defaults = loaded
        return loaded

    async def _draw_prompt(
        self,
        guild_id: int,
        category: str,
        outcomes: tuple[str, ...],
        *,
        values: dict[str, str] | None = None,
    ) -> str:
        async with self.bot.database.sessions() as session:
            overrides = await narration_db.flavor_overrides(session, guild_id)
        library = NarrationLibrary(defaults=self._defaults(), overrides=overrides)
        return self._deck(guild_id).draw(
            library,
            category,
            outcomes,
            values,
            fallback="No prompts configured for this category yet.",
        )

    @app_commands.command(name="nhie", description="Play a round of Never Have I Ever")
    @app_commands.describe(rating="Mild (SFW), Spicy (NSFW channel only), or Any")
    @app_commands.choices(rating=RATING_CHOICES)
    @app_commands.guild_only()
    async def nhie(
        self,
        interaction: discord.Interaction,
        rating: app_commands.Choice[str] | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        chosen_rating = Rating(rating.value) if rating else Rating.MILD
        nsfw = is_nsfw_channel(interaction.channel)
        try:
            outcomes = nhie_outcomes(chosen_rating, channel_is_nsfw=nsfw)
        except PartyGameError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        prompt = await self._draw_prompt(interaction.guild_id, NHIE_CATEGORY, outcomes)
        if _contains_spicy(outcomes) and not is_nsfw_channel(interaction.channel):
            await interaction.response.send_message(
                "This channel is no longer age-restricted (NSFW) — spicy prompts cannot be posted.",
                ephemeral=True,
            )
            return

        view = NhieView(
            self,
            guild_id=interaction.guild_id,
            rating=chosen_rating,
            prompt=prompt,
            includes_spicy=_contains_spicy(outcomes),
        )
        await interaction.response.send_message(
            embed=_nhie_embed(prompt, chosen_rating, view.state),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await view.attach_message(interaction)
        LOGGER.info(
            "nhie_prompt guild=%s user=%s rating=%s",
            interaction.guild_id,
            interaction.user.id,
            chosen_rating.value,
        )

    @app_commands.command(name="truthordare", description="Play a round of Truth or Dare")
    @app_commands.describe(
        choice="Pick Truth, Dare, Random — or omit to let the player choose with buttons",
        rating="Mild (SFW), Spicy (NSFW channel only), or Any",
        member="Put another member in the hot seat (defaults to you)",
    )
    @app_commands.choices(choice=TOD_CHOICES, rating=RATING_CHOICES)
    @app_commands.guild_only()
    async def truthordare(
        self,
        interaction: discord.Interaction,
        choice: app_commands.Choice[str] | None = None,
        rating: app_commands.Choice[str] | None = None,
        member: discord.Member | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        target: discord.abc.User = member or interaction.user
        if getattr(target, "bot", False):
            await interaction.response.send_message(
                "Bots don't play Truth or Dare.", ephemeral=True
            )
            return

        chosen_rating = Rating(rating.value) if rating else Rating.MILD
        nsfw = is_nsfw_channel(interaction.channel)
        if chosen_rating is Rating.SPICY and not nsfw:
            await interaction.response.send_message(
                "Spicy Truth or Dare can only be played in an age-restricted (NSFW) channel.",
                ephemeral=True,
            )
            return

        allowed = discord.AllowedMentions(users=[target], roles=False, everyone=False)
        if choice is None:
            picker = TodPickerView(
                self, guild_id=interaction.guild_id, target=target, rating=chosen_rating
            )
            embed = discord.Embed(
                title="Truth or Dare",
                description=f"{target.mention}, pick **Truth**, **Dare**, or **Random**!",
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=f"Rating: {chosen_rating.value}")
            await interaction.response.send_message(
                embed=embed, view=picker, allowed_mentions=allowed
            )
            await picker.attach_message(interaction)
            return

        kind, outcomes = tod_outcome(TodChoice(choice.value), chosen_rating, channel_is_nsfw=nsfw)
        prompt = await self._draw_prompt(
            interaction.guild_id,
            TOD_CATEGORY,
            outcomes,
            values={"user": target.display_name},
        )
        if _contains_spicy(outcomes) and not is_nsfw_channel(interaction.channel):
            await interaction.response.send_message(
                "This channel is no longer age-restricted (NSFW) — spicy prompts cannot be posted.",
                ephemeral=True,
            )
            return

        view = TodPromptView(
            self,
            guild_id=interaction.guild_id,
            target=target,
            rating=chosen_rating,
            kind=kind,
            prompt=prompt,
            includes_spicy=_contains_spicy(outcomes),
        )
        embed = _tod_prompt_embed(
            kind=kind,
            prompt=prompt,
            rating=chosen_rating,
            target_mention=target.mention,
        )
        await interaction.response.send_message(embed=embed, view=view, allowed_mentions=allowed)
        await view.attach_message(interaction)
        LOGGER.info(
            "truthordare_prompt guild=%s actor=%s target=%s kind=%s rating=%s",
            interaction.guild_id,
            interaction.user.id,
            target.id,
            kind,
            chosen_rating.value,
        )


async def setup(bot: EconomyBot) -> None:
    await bot.add_cog(PartyGamesCog(bot))
