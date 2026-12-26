"""Private owner-only `/archive` commands for story and server archival.

Every subcommand strictly checks ``ARCHIVE_OWNER_ID`` (never falling back to
``bot_owner_ids``, ``media_owner_id``, guild owner, or Administrator).
Responses, defers, edits, and followups are ephemeral, with an owner-DM
fallback only if an ephemeral interaction token expires during a long archive.
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.services.archive import (
    ArchiveAlreadyRunningError,
    ArchiveConfigurationError,
    ArchiveProgress,
    ArchiveRunResult,
    ArchiveService,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

PROGRESS_EDIT_INTERVAL_SECONDS = 5.0
MAX_LISTED_CHANNELS = 10
MAX_LISTED_ARCHIVES = 15
EMBED_FIELD_LIMIT = 1024
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_TOTAL_LIMIT = 6000


def _truncate_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[: limit - 1].rstrip() + "…"


def _truncate_embed_lines(
    lines: list[str],
    *,
    limit: int = EMBED_FIELD_LIMIT,
    extra_hidden: int = 0,
) -> str:
    if not lines or limit <= 0:
        return ""
    total_items = len(lines) + extra_hidden
    kept: list[str] = []
    used = 0
    for idx, raw_line in enumerate(lines):
        remaining_if_added = total_items - (idx + 1)
        more_if_added = f"\n… (+{remaining_if_added} more)" if remaining_if_added > 0 else ""
        sep = 1 if kept else 0
        if used + sep + len(raw_line) + len(more_if_added) <= limit:
            kept.append(raw_line)
            used += sep + len(raw_line)
            continue
        if not kept:
            more_count = total_items - 1
            more_line = f"\n… (+{more_count} more)" if more_count > 0 else ""
            avail = max(1, limit - len(more_line))
            return _truncate_text(raw_line, avail) + more_line
        hidden = total_items - len(kept)
        return "\n".join(kept) + f"\n… (+{hidden} more)"
    if extra_hidden > 0:
        return "\n".join(kept) + f"\n… (+{extra_hidden} more)"
    return "\n".join(kept)


def _truncate_embed_csv(
    items: tuple[str, ...],
    *,
    prefix: str = "",
    max_items: int = MAX_LISTED_CHANNELS,
    limit: int = EMBED_FIELD_LIMIT,
) -> str:
    if not items or limit <= 0:
        return _truncate_text(prefix, limit)
    shown = list(items[:max_items])
    extra = max(0, len(items) - len(shown))
    first_item = shown[0]
    while shown:
        body = ", ".join(shown)
        hidden = extra + (len(items[:max_items]) - len(shown))
        suffix = f" (+{hidden} more)" if hidden > 0 else ""
        candidate = f"{prefix}{body}{suffix}"
        if len(candidate) <= limit:
            return candidate
        shown.pop()
    hidden = len(items) - 1
    suffix = f" (+{hidden} more)" if hidden > 0 else ""
    avail = max(1, limit - len(prefix) - len(suffix))
    return _truncate_text(f"{prefix}{_truncate_text(first_item, avail)}{suffix}", limit)


def _remaining_field_budget(embed: discord.Embed, field_name: str) -> int:
    return max(0, min(EMBED_FIELD_LIMIT, EMBED_TOTAL_LIMIT - len(embed) - len(field_name)))


_PERMISSION_DENIED = "You do not have permission to use archive commands."
_INTENT_DISABLED_MESSAGE = (
    "Message Content Intent is currently disabled, so message text cannot be archived.\n"
    "To enable it:\n"
    "1. Turn on **Message Content Intent** in the Discord Developer Portal for this bot.\n"
    "2. Set `ENABLE_MESSAGE_CONTENT_INTENT=true` in the bot environment and restart."
)


class ArchiveCog(commands.Cog):
    group = app_commands.Group(
        name="archive",
        description="Private owner-only story and server archival tools",
        guild_only=True,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot
        self.service = ArchiveService(bot)

    def _is_owner(self, interaction: discord.Interaction) -> bool:
        owner_id = self.bot.settings.archive_owner_id
        return owner_id is not None and interaction.user.id == owner_id

    async def _send_completion_embed(
        self,
        interaction: discord.Interaction,
        embed: discord.Embed,
    ) -> None:
        delivery_errors = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
        try:
            await interaction.edit_original_response(content=None, embed=embed)
            return
        except delivery_errors:
            pass

        try:
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        except delivery_errors:
            LOGGER.info(
                "Interaction response unavailable for user %s; falling back to DM",
                interaction.user.id,
            )

        try:
            await interaction.user.send(embed=embed)
        except delivery_errors:
            LOGGER.warning(
                "Could not deliver archive completion embed to user %s via interaction or DM",
                interaction.user.id,
            )

    def _build_completion_embed(self, title: str, result: ArchiveRunResult) -> discord.Embed:
        manifest = result.manifest
        embed = discord.Embed(title=title, color=discord.Color.green())
        embed.add_field(
            name="Server",
            value=_truncate_text(manifest.guild_name, EMBED_FIELD_LIMIT),
            inline=True,
        )
        embed.add_field(
            name="Scope",
            value=_truncate_text(f"`{manifest.scope}`", EMBED_FIELD_LIMIT),
            inline=True,
        )
        embed.add_field(
            name="Channels Archived",
            value=str(len(manifest.channels)),
            inline=True,
        )
        embed.add_field(name="Skipped", value=str(len(manifest.skipped)), inline=True)
        embed.add_field(name="Messages", value=str(manifest.total_messages), inline=True)
        embed.add_field(
            name="Media",
            value=(
                f"{manifest.total_media_downloaded} downloaded, "
                f"{manifest.total_media_failed} failed"
            ),
            inline=True,
        )
        embed.add_field(
            name="Output Directory",
            value=_truncate_text(f"`{result.output_dir}`", EMBED_FIELD_LIMIT),
            inline=False,
        )
        if manifest.skipped:
            lines = [f"- `{sk.name}`: {sk.reason}" for sk in manifest.skipped[:5]]
            extra = len(manifest.skipped) - len(lines)
            budget = _remaining_field_budget(embed, "Skipped Summary")
            summary_value = _truncate_embed_lines(lines, limit=budget, extra_hidden=extra)
            if summary_value:
                embed.add_field(name="Skipped Summary", value=summary_value, inline=False)
        return embed

    def _make_progress_callback(self, interaction: discord.Interaction):
        last_edit = 0.0

        async def _on_progress(progress: ArchiveProgress) -> None:
            nonlocal last_edit
            now = time.monotonic()
            if progress.channels_done < progress.channels_total and (
                now - last_edit < PROGRESS_EDIT_INTERVAL_SECONDS
            ):
                return
            last_edit = now
            text = (
                f"Archiving… **{progress.channels_done}/{progress.channels_total}** channels "
                f"(current: `{progress.current_channel}`)\n"
                f"Messages: **{progress.messages_archived}** | "
                f"Media: **{progress.media_downloaded}** downloaded, "
                f"**{progress.media_failed}** failed"
            )
            with contextlib.suppress(
                discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError
            ):
                await interaction.edit_original_response(content=text)

        return _on_progress

    @group.command(name="status", description="Check story archive readiness for this server")
    async def status(self, interaction: discord.Interaction) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(_PERMISSION_DENIED, ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        readiness = await self.service.check_readiness(interaction.guild)
        color = (
            discord.Color.green()
            if readiness.message_content_enabled and readiness.output_dir_writable
            else discord.Color.orange()
        )
        embed = discord.Embed(title="Archive Readiness", color=color)
        embed.add_field(
            name="Message Content Intent",
            value="Enabled" if readiness.message_content_enabled else "Disabled",
            inline=True,
        )
        embed.add_field(
            name="Active Job",
            value="Running" if readiness.archive_running else "Idle",
            inline=True,
        )
        output_status = _truncate_text(
            (
                f"`{readiness.output_dir}` (writable)"
                if readiness.output_dir_writable
                else f"`{readiness.output_dir}` (NOT writable: {readiness.output_dir_error})"
            ),
            EMBED_FIELD_LIMIT,
        )
        embed.add_field(name="Output Directory", value=output_status, inline=False)
        embed.add_field(
            name="Readable Channels",
            value=str(readiness.readable_channels),
            inline=True,
        )
        embed.add_field(
            name="Inaccessible Channels",
            value=str(len(readiness.inaccessible_channels)),
            inline=True,
        )
        if readiness.inaccessible_channels:
            budget = _remaining_field_budget(embed, "Inaccessible List")
            listed = _truncate_embed_csv(
                readiness.inaccessible_channels,
                max_items=MAX_LISTED_CHANNELS,
                limit=budget,
            )
            embed.add_field(name="Inaccessible List", value=listed, inline=False)

        if readiness.missing_manage_threads_channels:
            budget = _remaining_field_budget(embed, "Missing Manage Threads")
            listed = _truncate_embed_csv(
                readiness.missing_manage_threads_channels,
                prefix="Archived private threads may be skipped in: ",
                max_items=MAX_LISTED_CHANNELS,
                limit=budget,
            )
            embed.add_field(
                name="Missing Manage Threads",
                value=listed,
                inline=False,
            )
        else:
            embed.add_field(
                name="Manage Threads",
                value="Granted in all readable channels",
                inline=False,
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @group.command(name="list", description="List recent saved story archives")
    async def list_archives(self, interaction: discord.Interaction) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(_PERMISSION_DENIED, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        summaries = await self.service.list_archives()
        if not summaries:
            await interaction.followup.send(
                f"No saved archives found under `{self.service.output_root()}`.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=f"Saved Archives (showing up to {MAX_LISTED_ARCHIVES})",
            color=discord.Color.blurple(),
        )
        lines: list[str] = []
        for summary in summaries[:MAX_LISTED_ARCHIVES]:
            lines.append(
                f"**{summary.guild_name}** (`{summary.scope}`) — `{summary.completed_at}`\n"
                f"Channels: {summary.channel_count} (skipped {summary.skipped_count}) | "
                f"Messages: {summary.total_messages} | "
                f"Media: {summary.total_media_downloaded} ok / "
                f"{summary.total_media_failed} failed\n"
                f"`{summary.archive_dir}`"
            )
        desc_limit = min(EMBED_DESCRIPTION_LIMIT, EMBED_TOTAL_LIMIT - len(embed))
        embed.description = _truncate_text("\n\n".join(lines), desc_limit)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @group.command(
        name="server",
        description="Archive all readable channels and threads in this server",
    )
    @app_commands.describe(
        merge_consecutive="Merge consecutive posts by the same speaker into readable turns",
        download_media="Download Discord-hosted attachments, embed images, and stickers",
        include_threads="Include active and archived threads and forum posts",
        filter_ooc=(
            "Strip standalone OOC lines from Markdown story output (raw JSON is always lossless)"
        ),
    )
    async def archive_server(
        self,
        interaction: discord.Interaction,
        merge_consecutive: bool = True,
        download_media: bool = True,
        include_threads: bool = True,
        filter_ooc: bool = False,
    ) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(_PERMISSION_DENIED, ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        if not self.service.is_message_content_enabled():
            await interaction.response.send_message(_INTENT_DISABLED_MESSAGE, ephemeral=True)
            return
        if self.service.is_running(interaction.guild.id):
            await interaction.response.send_message(
                f"An archive is already running for **{interaction.guild.name}**.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        progress_cb = self._make_progress_callback(interaction)
        try:
            result = await self.service.archive_guild(
                interaction.guild,
                requested_by_user_id=interaction.user.id,
                merge_consecutive=merge_consecutive,
                download_media=download_media,
                include_threads=include_threads,
                filter_ooc=filter_ooc,
                progress_cb=progress_cb,
            )
        except (ArchiveAlreadyRunningError, ArchiveConfigurationError) as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        embed = self._build_completion_embed("Server Archive Complete", result)
        await self._send_completion_embed(interaction, embed)

    @group.command(name="channel", description="Archive a single channel, thread, or forum")
    @app_commands.describe(
        channel="Channel, thread, or forum to archive (defaults to the current channel)",
        merge_consecutive="Merge consecutive posts by the same speaker into readable turns",
        download_media="Download Discord-hosted attachments, embed images, and stickers",
        include_threads="Include active and archived threads (or posts for a forum)",
        filter_ooc=(
            "Strip standalone OOC lines from Markdown story output (raw JSON is always lossless)"
        ),
    )
    async def archive_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.Thread | discord.ForumChannel | None = None,
        merge_consecutive: bool = True,
        download_media: bool = True,
        include_threads: bool = True,
        filter_ooc: bool = False,
    ) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(_PERMISSION_DENIED, ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        target = channel if channel is not None else interaction.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread, discord.ForumChannel)):
            await interaction.response.send_message(
                "Please select a text channel, thread, or forum channel to archive.",
                ephemeral=True,
            )
            return
        if not self.service.is_message_content_enabled():
            await interaction.response.send_message(_INTENT_DISABLED_MESSAGE, ephemeral=True)
            return
        if self.service.is_running(interaction.guild.id):
            await interaction.response.send_message(
                f"An archive is already running for **{interaction.guild.name}**.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        progress_cb = self._make_progress_callback(interaction)
        try:
            result = await self.service.archive_channel(
                interaction.guild,
                target,
                requested_by_user_id=interaction.user.id,
                merge_consecutive=merge_consecutive,
                download_media=download_media,
                include_threads=include_threads,
                filter_ooc=filter_ooc,
                progress_cb=progress_cb,
            )
        except (ArchiveAlreadyRunningError, ArchiveConfigurationError) as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        embed = self._build_completion_embed("Channel Archive Complete", result)
        await self._send_completion_embed(interaction, embed)


async def setup(bot: EconomyBot) -> None:
    await bot.add_cog(ArchiveCog(bot))
