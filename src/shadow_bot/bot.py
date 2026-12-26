from __future__ import annotations

import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.config import Settings
from shadow_bot.db.session import Database
from shadow_bot.domain.logging import DEFAULT_MESSAGE_CACHE_SIZE
from shadow_bot.domain.narration import load_event_library
from shadow_bot.domain.party_games import load_party_prompts
from shadow_bot.logging_config import configure_logging
from shadow_bot.services.audit_log import AuditLogService
from shadow_bot.services.tickets import TicketService

LOGGER = logging.getLogger(__name__)

#: Every cog the bot loads at startup. Keep this list authoritative — the import
#: smoke test in tests/test_extensions.py walks it, so a bad module path fails
#: the test suite instead of crashing the running bot.
EXTENSIONS: tuple[str, ...] = (
    "shadow_bot.cogs.health",
    "shadow_bot.cogs.member_lifecycle",
    "shadow_bot.cogs.setup",
    "shadow_bot.cogs.economy",
    "shadow_bot.cogs.admin",
    "shadow_bot.cogs.income",
    "shadow_bot.cogs.activities",
    "shadow_bot.cogs.games",
    "shadow_bot.cogs.media",
    "shadow_bot.cogs.store",
    "shadow_bot.cogs.flavor",
    "shadow_bot.cogs.interest",
    "shadow_bot.cogs.permissions",
    "shadow_bot.cogs.roulette",
    "shadow_bot.cogs.party_games",
    "shadow_bot.cogs.logging_cog",
    "shadow_bot.cogs.tickets",
    "shadow_bot.cogs.archive",
)


class EconomyBot(commands.Bot):
    def __init__(self, settings: Settings, database: Database) -> None:
        intents = discord.Intents.default()
        intents.members = settings.enable_members_intent
        intents.message_content = settings.enable_message_content_intent
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            max_messages=DEFAULT_MESSAGE_CACHE_SIZE,
        )
        self.settings = settings
        self.database = database
        self.audit_log = AuditLogService(self)
        self.tickets = TicketService(self)
        #: Narration defaults (M9): read once at startup from EVENTS_DIR, with
        #: the packaged copy as a fallback. GamesCog and ActivitiesCog both
        #: build their per-guild NarrationLibrary from this same dict, layered
        #: with that guild's FlavorText overrides. There is no live reload —
        #: only Donovan edits these files, and a restart is cheap enough that a
        #: reload command would be public-facing complexity nothing needs.
        self.narration_defaults = load_event_library(settings.events_dir)
        self.party_defaults = load_party_prompts(settings.events_dir)
        #: One shared session for Radarr/Sonarr calls (M10), opened here rather
        #: than per-request so connections are pooled and TCP handshakes aren't
        #: repeated on every /request_movie. Created in setup_hook rather than
        #: __init__ because aiohttp wants a running event loop.
        self.http_session: aiohttp.ClientSession = None  # type: ignore[assignment]

    async def setup_hook(self) -> None:
        await self.database.check_connection()
        self.http_session = aiohttp.ClientSession()

        sections = sum(len(lines) for lines in self.narration_defaults.values())
        LOGGER.info(
            "Loaded narration: %s section(s), %s line(s) (EVENTS_DIR=%s)",
            len(self.narration_defaults),
            sections,
            self.settings.events_dir or "unset — using packaged defaults",
        )

        for extension in EXTENSIONS:
            await self.load_extension(extension)
            LOGGER.info("Loaded extension %s", extension)

        if self.settings.test_guild_id:
            guild = discord.Object(id=self.settings.test_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            LOGGER.info("Synced %s command(s) to test guild %s", len(synced), guild.id)
        else:
            synced = await self.tree.sync()
            LOGGER.info("Synced %s global command(s)", len(synced))

    async def close(self) -> None:
        if self.http_session is not None:
            await self.http_session.close()
        await self.database.close()
        await super().close()

    async def on_ready(self) -> None:
        if self.user is not None:
            LOGGER.info(
                "Ready as %s (%s) in %s guild(s)", self.user, self.user.id, len(self.guilds)
            )


async def _tree_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    if isinstance(error, app_commands.CheckFailure):
        message = "You do not have permission to use that command here."
        LOGGER.info("Rejected command from %s: %s", interaction.user.id, error)
    else:
        message = "That command could not be completed. The error has been logged."
        LOGGER.exception("Application command failed", exc_info=error)

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def run_bot() -> None:
    settings = Settings.from_environment()
    configure_logging(settings.log_level)
    database = Database(settings.database_url)
    bot = EconomyBot(settings, database)
    bot.tree.error(_tree_error)
    async with bot:
        await bot.start(settings.discord_token)
