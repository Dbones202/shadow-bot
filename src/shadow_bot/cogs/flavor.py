"""Per-guild narration editing: `/flavor add|list|remove|reset|placeholders`.

Administrators can customize any of the 16 narration sections per server. When
a guild has one or more custom lines for a section, `NarrationLibrary` uses
only those lines for that section; resetting or removing the last custom line
immediately restores the shipped / `EVENTS_DIR` defaults.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import economy
from shadow_bot.db import narration as narration_db
from shadow_bot.db.models import FlavorText, GuildSettings
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.history import PAGE_SIZE, PageWindow, compute_page
from shadow_bot.domain.narration import (
    FLAVOR_SECTIONS,
    SECTION_PLACEHOLDERS,
    NarrationError,
    preview_flavor_line,
    validate_flavor_line,
    validate_flavor_section,
)
from shadow_bot.domain.permissions import Capability

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

CATEGORY_CHOICES = [
    app_commands.Choice(name="work", value="work"),
    app_commands.Choice(name="crime", value="crime"),
    app_commands.Choice(name="steal", value="steal"),
    app_commands.Choice(name="slut", value="slut"),
    app_commands.Choice(name="hungrygames", value="hungrygames"),
    app_commands.Choice(name="nhie", value="nhie"),
    app_commands.Choice(name="truthordare", value="truthordare"),
]


class FlavorListPagerView(discord.ui.View):
    """Prev/Next pager for `/flavor list`, locked to the invoking admin."""

    def __init__(
        self,
        cog: FlavorCog,
        *,
        viewer_id: int,
        guild_id: int,
        category: str,
        outcome: str | None,
        window: PageWindow,
    ) -> None:
        super().__init__(timeout=180)
        self._cog = cog
        self._viewer_id = viewer_id
        self._guild_id = guild_id
        self._category = category
        self._outcome = outcome
        self._page = window.page
        self._sync_buttons(window)

    def _sync_buttons(self, window: PageWindow) -> None:
        self.prev_button.disabled = not window.has_prev
        self.next_button.disabled = not window.has_next

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._viewer_id:
            await interaction.response.send_message(
                "Run `/flavor list` yourself to browse narration lines.", ephemeral=True
            )
            return False
        standing, _grant = await resolve_capability(
            self._cog.bot, interaction, Capability.MANAGE_SETTINGS
        )
        if standing is Authority.NONE:
            await interaction.response.send_message(
                "You no longer have the **Manage settings** capability.", ephemeral=True
            )
            return False
        return True

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        embed, window = await self._cog._build_lines_embed(
            guild_id=self._guild_id,
            category=self._category,
            outcome=self._outcome,
            page=self._page + delta,
        )
        self._page = window.page
        self._sync_buttons(window)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[FlavorListPagerView]
    ) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[FlavorListPagerView]
    ) -> None:
        await self._turn(interaction, 1)


def _format_flavor_entry(row: FlavorText, *, show_section: bool) -> str:
    short_id = row.id.hex[:8]
    prefix = f"`[{row.activity_key}.{row.outcome}]` " if show_section else ""
    return f"`{short_id}` — {prefix}{row.text}"


class FlavorCog(commands.Cog):
    """Per-guild narration management under `/flavor`."""

    group = app_commands.Group(
        name="flavor",
        description="Customize narration lines for activities and games",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    # --- Guards --------------------------------------------------------------

    async def _authorise(self, interaction: discord.Interaction) -> GuildSettings | None:
        assert interaction.guild_id is not None
        standing, _grant = await resolve_capability(
            self.bot, interaction, Capability.MANAGE_SETTINGS
        )
        if standing is Authority.NONE:
            await interaction.response.send_message(
                "You need the **Manage settings** capability (or be the server owner) "
                "to manage narration lines.",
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

    # --- Autocomplete --------------------------------------------------------

    async def _outcome_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        category = getattr(interaction.namespace, "category", None)
        if isinstance(category, app_commands.Choice):
            category_value = category.value
        else:
            category_value = str(category).lower() if category else ""

        outcomes: list[str]
        if category_value in FLAVOR_SECTIONS:
            outcomes = list(FLAVOR_SECTIONS[category_value])
        else:
            seen: dict[str, None] = {}
            for section_outcomes in FLAVOR_SECTIONS.values():
                for out in section_outcomes:
                    seen.setdefault(out, None)
            outcomes = list(seen)

        needle = current.lower()
        return [
            app_commands.Choice(name=out, value=out) for out in outcomes if needle in out.lower()
        ][:25]

    async def _line_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        async with self.bot.database.sessions() as session:
            rows = await narration_db.list_flavor_lines(session, interaction.guild_id)
        needle = current.lower()
        choices: list[app_commands.Choice[str]] = []
        for row in rows:
            short_id = row.id.hex[:8]
            label = f"[{row.activity_key}.{row.outcome}] {short_id}: {row.text}"
            if needle and needle not in label.lower() and needle not in str(row.id).lower():
                continue
            choices.append(app_commands.Choice(name=label[:100], value=str(row.id)))
            if len(choices) >= 25:
                break
        return choices

    # --- Helpers -------------------------------------------------------------

    def _default_line_count(self, category: str, outcome: str) -> int:
        key = (category, outcome)
        if key in self.bot.narration_defaults:
            return len(self.bot.narration_defaults[key])
        party_defaults = getattr(self.bot, "party_defaults", None) or {}
        return len(party_defaults.get(key, []))

    def _build_overview_embed(self, counts: dict[tuple[str, str], int]) -> discord.Embed:
        embed = discord.Embed(
            title="Server narration overrides",
            description=(
                "Sections with custom lines replace the default library for that section. "
                "Use `/flavor list category:...` to view individual lines."
            ),
            color=discord.Color.blurple(),
        )
        for category, outcomes in FLAVOR_SECTIONS.items():
            lines: list[str] = []
            for outcome in outcomes:
                custom = counts.get((category, outcome), 0)
                default_count = self._default_line_count(category, outcome)
                if custom:
                    lines.append(
                        f"`{outcome}` — **{custom} custom** (overrides {default_count} default)"
                    )
                else:
                    lines.append(f"`{outcome}` — default ({default_count} lines)")
            embed.add_field(name=category, value="\n".join(lines), inline=False)
        return embed

    async def _build_lines_embed(
        self,
        *,
        guild_id: int,
        category: str,
        outcome: str | None,
        page: int,
    ) -> tuple[discord.Embed, PageWindow]:
        async with self.bot.database.sessions() as session:
            rows = await narration_db.list_flavor_lines(
                session, guild_id, category=category, outcome=outcome
            )

        total = len(rows)
        window = compute_page(max(1, page), total, page_size=PAGE_SIZE)
        page_rows = rows[window.offset : window.offset + window.limit]

        section_title = f"{category}.{outcome}" if outcome else category
        if not page_rows:
            if outcome:
                default_count = self._default_line_count(category, outcome)
                description = (
                    f"No custom lines for `{section_title}`. "
                    f"Currently using **{default_count}** default line(s)."
                )
            else:
                description = (
                    f"No custom lines for `{category}`. Currently using the default library."
                )
        else:
            show_section = outcome is None
            description = "\n".join(
                _format_flavor_entry(row, show_section=show_section) for row in page_rows
            )

        embed = discord.Embed(
            title=f"Custom narration — {section_title}",
            description=description,
            color=discord.Color.blurple(),
        )
        line_word = "line" if total == 1 else "lines"
        embed.set_footer(
            text=f"Page {window.page} of {window.total_pages} · {total:,} custom {line_word}"
        )
        return embed, window

    # --- Commands ------------------------------------------------------------

    @group.command(name="add", description="Add a custom narration line for this server")
    @app_commands.describe(
        category="Which activity or game category",
        outcome="Which outcome section (e.g. success, failure, kill)",
        text="The narration line, using placeholders like {user} and {amount}",
    )
    @app_commands.choices(category=CATEGORY_CHOICES)
    @app_commands.autocomplete(outcome=_outcome_autocomplete)
    async def add(
        self,
        interaction: discord.Interaction,
        category: app_commands.Choice[str],
        outcome: str,
        text: str,
    ) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return

        try:
            cat, out = validate_flavor_section(category.value, outcome)
            cleaned = validate_flavor_line(cat, out, text)
        except NarrationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            try:
                row = await narration_db.add_flavor_line(
                    session,
                    interaction.guild_id,
                    category=cat,
                    outcome=out,
                    text=cleaned,
                )
                await session.flush()
                counts = await narration_db.count_flavor_by_section(session, interaction.guild_id)
            except NarrationError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            short_id = row.id.hex[:8]
            section_count = counts.get((cat, out), 1)

        style = CurrencyStyle.from_settings(settings)
        sample = preview_flavor_line(cat, out, cleaned, style, game_name=settings.game_name)
        embed = discord.Embed(
            title=f"Added line to {cat}.{out}",
            description=cleaned,
            color=discord.Color.green(),
        )
        embed.add_field(name="Preview", value=sample, inline=False)
        embed.set_footer(
            text=(
                f"ID: {short_id} · {section_count} custom line(s) in {cat}.{out} "
                "(custom lines replace defaults; use /flavor reset to restore defaults)"
            )
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        LOGGER.info(
            "flavor_add guild=%s actor=%s section=%s.%s id=%s",
            interaction.guild_id,
            interaction.user.id,
            cat,
            out,
            short_id,
        )

    @group.command(name="list", description="View this server's custom narration lines")
    @app_commands.describe(
        category="Optional category to inspect (omit for an overview of all sections)",
        outcome="Optional outcome within the category",
        page="Page number (10 lines per page)",
    )
    @app_commands.choices(category=CATEGORY_CHOICES)
    @app_commands.autocomplete(outcome=_outcome_autocomplete)
    async def list_lines(
        self,
        interaction: discord.Interaction,
        category: app_commands.Choice[str] | None = None,
        outcome: str | None = None,
        page: app_commands.Range[int, 1] = 1,
    ) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return
        assert interaction.guild_id is not None

        if category is None:
            if outcome is not None:
                await interaction.response.send_message(
                    "Pick a `category` as well when filtering by `outcome`.", ephemeral=True
                )
                return
            async with self.bot.database.sessions() as session:
                counts = await narration_db.count_flavor_by_section(session, interaction.guild_id)
            embed = self._build_overview_embed(counts)
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        cat = category.value
        out: str | None = None
        if outcome is not None:
            try:
                cat, out = validate_flavor_section(cat, outcome)
            except NarrationError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return

        embed, window = await self._build_lines_embed(
            guild_id=interaction.guild_id, category=cat, outcome=out, page=page
        )
        if window.total_pages > 1:
            view = FlavorListPagerView(
                self,
                viewer_id=interaction.user.id,
                guild_id=interaction.guild_id,
                category=cat,
                outcome=out,
                window=window,
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="remove", description="Remove one custom narration line by ID")
    @app_commands.describe(line="Pick a line from autocomplete or enter its short ID prefix")
    @app_commands.autocomplete(line=_line_autocomplete)
    async def remove(self, interaction: discord.Interaction, line: str) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions.begin() as session:
            matches = await narration_db.find_flavor_line_by_prefix(
                session, interaction.guild_id, prefix=line
            )
            if not matches:
                await interaction.response.send_message(
                    f"No custom narration line matches `{line}`.", ephemeral=True
                )
                return
            if len(matches) > 1:
                ids = ", ".join(f"`{m.id.hex[:8]}`" for m in matches[:5])
                await interaction.response.send_message(
                    f"`{line}` matches multiple lines ({ids}). Give a longer ID prefix.",
                    ephemeral=True,
                )
                return
            target = matches[0]
            cat, out, removed_text = target.activity_key, target.outcome, target.text
            short_id = target.id.hex[:8]
            await narration_db.remove_flavor_line(session, interaction.guild_id, line_id=target.id)
            await session.flush()
            counts = await narration_db.count_flavor_by_section(session, interaction.guild_id)
            remaining = counts.get((cat.lower(), out.lower()), 0)

        tail = (
            f"{remaining} custom line(s) remain in `{cat}.{out}`."
            if remaining
            else f"`{cat}.{out}` now uses the default narration library again."
        )
        await interaction.response.send_message(
            f"Removed `{short_id}` from `{cat}.{out}`:\n> {removed_text}\n{tail}",
            ephemeral=True,
        )
        LOGGER.info(
            "flavor_remove guild=%s actor=%s section=%s.%s id=%s remaining=%s",
            interaction.guild_id,
            interaction.user.id,
            cat,
            out,
            short_id,
            remaining,
        )

    @group.command(
        name="reset",
        description="Clear all custom lines for a section so it uses defaults again",
    )
    @app_commands.describe(category="Category to reset", outcome="Outcome section to reset")
    @app_commands.choices(category=CATEGORY_CHOICES)
    @app_commands.autocomplete(outcome=_outcome_autocomplete)
    async def reset(
        self,
        interaction: discord.Interaction,
        category: app_commands.Choice[str],
        outcome: str,
    ) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return

        try:
            cat, out = validate_flavor_section(category.value, outcome)
        except NarrationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            removed = await narration_db.clear_flavor_section(
                session, interaction.guild_id, category=cat, outcome=out
            )

        if removed == 0:
            await interaction.response.send_message(
                f"`{cat}.{out}` had no custom lines — it is already using the default library.",
                ephemeral=True,
            )
            return

        line_word = "line" if removed == 1 else "lines"
        await interaction.response.send_message(
            f"Cleared **{removed}** custom {line_word} from `{cat}.{out}`. "
            "It now uses the default narration library.",
            ephemeral=True,
        )
        LOGGER.info(
            "flavor_reset guild=%s actor=%s section=%s.%s removed=%s",
            interaction.guild_id,
            interaction.user.id,
            cat,
            out,
            removed,
        )

    @group.command(
        name="placeholders",
        description="Show the available {placeholders} for a narration section",
    )
    @app_commands.describe(category="Category", outcome="Outcome section")
    @app_commands.choices(category=CATEGORY_CHOICES)
    @app_commands.autocomplete(outcome=_outcome_autocomplete)
    async def placeholders(
        self,
        interaction: discord.Interaction,
        category: app_commands.Choice[str],
        outcome: str,
    ) -> None:
        settings = await self._authorise(interaction)
        if settings is None:
            return

        try:
            cat, out = validate_flavor_section(category.value, outcome)
        except NarrationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        known = sorted(SECTION_PLACEHOLDERS[(cat, out)])
        if not known:
            embed = discord.Embed(
                title=f"Placeholders for {cat}.{out}",
                description="This section uses plain text with no `{placeholders}`.",
                color=discord.Color.blurple(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        style = CurrencyStyle.from_settings(settings)
        sample_template = " · ".join(f"{{{name}}}" for name in known)
        sample_rendered = preview_flavor_line(
            cat, out, sample_template, style, game_name=settings.game_name
        )
        embed = discord.Embed(
            title=f"Placeholders for {cat}.{out}",
            description=", ".join(f"`{{{name}}}`" for name in known),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Sample values", value=sample_rendered, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FlavorCog(bot))  # type: ignore[arg-type]
