"""Media requests: `/request_movie`, `/request_tv`, `/report_issue`,
`/media allow|revoke|list|requests`, and `/media channel set|clear|show`.

Requests go through a Radarr/Sonarr `lookup` search so the requester can
confirm they picked the right title before anything is added — no separate
IMDb API call is needed, since both apps' lookup responses already carry an
`imdbId`. The allowlist and the completion notifications are both global
rather than per-guild: Donovan runs one Radarr/Sonarr pair, one owner id
(`MEDIA_OWNER_ID`) gates who can be added to it, and that gate is deliberately
not `bot_owner_ids` — see config.py's docstring on the field.

The daily poller mirrors the pacing pattern GamesCog already uses for its round
clock: state lives in `media_requests`, not in memory, so a restart never loses
track of what is still pending.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import logging as logging_db
from shadow_bot.db import media as media_db
from shadow_bot.db.models import MediaRequest
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.history import PageWindow, compute_page
from shadow_bot.domain.media import (
    MediaCandidate,
    MediaState,
    MediaStatusInfo,
    RequestRow,
    escape_markdown,
    filter_hidden_root_folders,
    format_request_row,
    format_request_status,
    format_search_status,
    has_completed_search_command,
    has_recent_grab,
    movie_is_downloaded,
    record_is_in_hidden_folder,
    record_matches_request_ids,
    resolve_movie_status,
    resolve_series_status,
    series_is_downloaded,
)
from shadow_bot.domain.permissions import Capability
from shadow_bot.services._arr_client import (
    ArrBadRequestError,
    ArrError,
    ArrGatewayTimeoutError,
    ArrNotFoundError,
)
from shadow_bot.services.radarr import RadarrClient
from shadow_bot.services.sonarr import SonarrClient

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

#: How often the completion poller checks Radarr/Sonarr. Donovan explicitly
#: asked for once a day rather than anything tighter — these downloads take
#: hours regardless, and a daily check is plenty responsive for a notification
#: that isn't time-critical.
POLL_HOURS = 24

MAX_RESULTS = 5
REQUESTS_PAGE_SIZE = 10
ARR_CONCURRENCY = 5
FOLLOWUP_POLL_INTERVALS: tuple[float, ...] = (2.0, 2.5, 3.0, 3.5)
FOLLOWUP_MAX_SECONDS = 15.0
FOLLOWUP_EDIT_RESERVE_SECONDS = 1.5
RECENT_GRAB_WINDOW_SECONDS = 120

_GENERIC_ADD_FAILURE = "That request failed to reach Radarr/Sonarr. Try again in a moment."
_AMBIGUOUS_ADD_FAILURE = (
    "The request was interrupted while talking to Radarr/Sonarr — it may still have gone "
    "through. Check `/media requests` or search again in a moment before retrying."
)
_DB_RECORD_FAILURE = (
    "Your request reached Radarr/Sonarr, but Shadow Bot hit a database error "
    "while recording it — please let the bot owner know."
)
_EMBED_DESCRIPTION_LIMIT = 4096


class MediaSearchError(RuntimeError):
    """Radarr/Sonarr isn't configured, or the request to it failed."""


def _status_embed_color(state: MediaState) -> discord.Color:
    if state is MediaState.IN_LIBRARY:
        return discord.Color.green()
    if state is MediaState.NOT_IN_LIBRARY:
        return discord.Color.blue()
    if state in {
        MediaState.SEARCHING,
        MediaState.QUEUED,
        MediaState.DOWNLOADING,
        MediaState.IMPORT_PENDING,
    }:
        return discord.Color.blurple()
    if state in {MediaState.STALLED, MediaState.NOT_FOUND, MediaState.UNRELEASED}:
        return discord.Color.gold()
    return discord.Color.light_grey()


async def _safe_edit_original(interaction: discord.Interaction, *, content: str) -> None:
    try:
        await interaction.edit_original_response(content=content)
    except discord.HTTPException:
        LOGGER.debug("Could not edit original ephemeral response for user %s", interaction.user.id)


def _candidate_claim_key(
    candidate: MediaCandidate, media_type: str, index: int
) -> tuple[str, int | str]:
    claim_id = candidate.tmdb_id if media_type == "movie" else candidate.tvdb_id
    if claim_id is not None:
        return (media_type, claim_id)
    return (media_type, f"idx:{index}")


class ResultButton(discord.ui.Button):
    def __init__(
        self,
        cog: MediaCog,
        candidate: MediaCandidate,
        media_type: str,
        index: int,
        *,
        enabled: bool | None = None,
    ) -> None:
        is_enabled = (not candidate.already_in_library) if enabled is None else enabled
        super().__init__(
            label=candidate.display_title[:80],
            style=discord.ButtonStyle.primary if is_enabled else discord.ButtonStyle.secondary,
            disabled=not is_enabled,
            row=index // 5,
        )
        self._cog = cog
        self._candidate = candidate
        self._media_type = media_type
        self._claim_key = _candidate_claim_key(candidate, media_type, index)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if isinstance(view, ResultView):
            if (
                self.disabled
                or self._claim_key in view._claimed_keys
                or self._claim_key in view._in_flight_keys
            ):
                await interaction.response.send_message(
                    "That request is already being processed.", ephemeral=True
                )
                return
            view._in_flight_keys.add(self._claim_key)
        elif self.disabled:
            await interaction.response.send_message(
                "That request is already being processed.", ephemeral=True
            )
            return

        keep_claimed = True
        try:
            result = await self._cog.handle_selection(
                interaction, self._candidate, self._media_type, source_view=view
            )
            keep_claimed = True if result is None else bool(result)
        finally:
            if isinstance(view, ResultView):
                view._in_flight_keys.discard(self._claim_key)
                if keep_claimed:
                    view._claimed_keys.add(self._claim_key)
                    self.disabled = True
            elif keep_claimed:
                self.disabled = True
        if keep_claimed and isinstance(view, ResultView):
            await view.disable_claimed_button(self)


class ResultView(discord.ui.View):
    """Search results are only good for a few minutes — after that Radarr's
    picture of "already in library" may be stale, so the view times out and the
    buttons stop working rather than silently double-requesting something."""

    def __init__(
        self,
        cog: MediaCog,
        candidates: Sequence[MediaCandidate],
        media_type: str,
        *,
        statuses: Sequence[MediaStatusInfo] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self._claimed_keys: set[tuple[str, int | str]] = set()
        self._in_flight_keys: set[tuple[str, int | str]] = set()
        self._search_interaction: discord.Interaction | None = None
        self._search_message_id: int | None = None
        for index, candidate in enumerate(candidates[:MAX_RESULTS]):
            enabled: bool | None = None
            if statuses is not None and index < len(statuses):
                enabled = statuses[index].state is MediaState.NOT_IN_LIBRARY
            self.add_item(ResultButton(cog, candidate, media_type, index, enabled=enabled))

    def bind_search_message(self, interaction: discord.Interaction, message_id: int) -> None:
        self._search_interaction = interaction
        self._search_message_id = message_id

    async def disable_claimed_button(self, button: ResultButton) -> None:
        button.disabled = True
        if self._search_interaction is not None and self._search_message_id is not None:
            try:
                await self._search_interaction.followup.edit_message(
                    self._search_message_id, view=self
                )
            except discord.HTTPException:
                LOGGER.debug("Could not disable result button after claim")


class MediaRequestsPagerView(discord.ui.View):
    """Prev/Next pager for `/media requests`, locked to the user who ran it."""

    def __init__(
        self,
        cog: MediaCog,
        *,
        viewer_id: int,
        is_owner: bool,
        rows: list[RequestRow],
        unchecked_count: int,
        window: PageWindow,
    ) -> None:
        super().__init__(timeout=180)
        self._cog = cog
        self._viewer_id = viewer_id
        self._is_owner = is_owner
        self._rows = rows
        self._unchecked_count = unchecked_count
        self._page = window.page
        self._sync_buttons(window)

    def _sync_buttons(self, window: PageWindow) -> None:
        self.prev_button.disabled = not window.has_prev
        self.next_button.disabled = not window.has_next

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._viewer_id:
            await interaction.response.send_message(
                "Run `/media requests` yourself to browse pending requests.", ephemeral=True
            )
            return False
        if not self._cog._is_owner(interaction):
            async with self._cog.bot.database.sessions() as session:
                allowed = await media_db.is_allowed(session, interaction.user.id)
            if not allowed:
                await interaction.response.send_message(
                    "You're no longer on the list of people who can view media requests.",
                    ephemeral=True,
                )
                return False
        return True

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        embed, window = self._cog._build_requests_embed(
            self._rows,
            unchecked_count=self._unchecked_count,
            page=self._page + delta,
        )
        self._page = window.page
        self._sync_buttons(window)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MediaRequestsPagerView],
    ) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[MediaRequestsPagerView],
    ) -> None:
        await self._turn(interaction, 1)


class MediaCog(commands.Cog):
    group = app_commands.Group(
        name="media",
        description="Manage media requests, allowlist, and notifications",
        guild_only=True,
        # Subcommands check authority in code rather than declaring
        # `default_permissions` on the group: `allow`/`revoke`/`list` are
        # media-owner-only (`_is_owner`), `requests` allows media owner or
        # allowlisted users, `channel set`/`clear` allow media owner or
        # economy admins (`_can_configure_channel`), and `channel show` is open.
    )

    channel_group = app_commands.Group(
        name="channel",
        description="Configure this server's media broadcast channel",
        parent=group,
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()

    # --- Authority --------------------------------------------------------

    def _is_owner(self, interaction: discord.Interaction) -> bool:
        owner_id = self.bot.settings.media_owner_id
        return owner_id is not None and interaction.user.id == owner_id

    async def _can_configure_channel(self, interaction: discord.Interaction) -> bool:
        if self._is_owner(interaction):
            return True
        standing, _grant = await resolve_capability(
            self.bot, interaction, Capability.MANAGE_SETTINGS
        )
        return standing is not Authority.NONE

    async def _guild_media_channel(self, guild_id: int) -> discord.abc.Messageable | None:
        async with self.bot.database.sessions() as session:
            channel_id = await media_db.get_media_channel(session, guild_id)
        if channel_id is None:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                LOGGER.warning(
                    "Could not reach media channel %s for guild %s", channel_id, guild_id
                )
                return None
        return channel

    def _radarr(self) -> RadarrClient:
        settings = self.bot.settings
        if not (settings.radarr_url and settings.radarr_api_key):
            raise MediaSearchError("Radarr is not configured.")
        return RadarrClient(
            self.bot.http_session, base_url=settings.radarr_url, api_key=settings.radarr_api_key
        )

    def _sonarr(self) -> SonarrClient:
        settings = self.bot.settings
        if not (settings.sonarr_url and settings.sonarr_api_key):
            raise MediaSearchError("Sonarr is not configured.")
        return SonarrClient(
            self.bot.http_session, base_url=settings.sonarr_url, api_key=settings.sonarr_api_key
        )

    def _arr_configured(self, media_type: str) -> bool:
        settings = self.bot.settings
        if media_type == "movie":
            return bool(settings.radarr_url and settings.radarr_api_key)
        return bool(settings.sonarr_url and settings.sonarr_api_key)

    def _client_for(self, media_type: str) -> RadarrClient | SonarrClient:
        return self._radarr() if media_type == "movie" else self._sonarr()

    def _hidden_folders_for(self, media_type: str) -> frozenset[str]:
        settings = self.bot.settings
        if media_type == "movie":
            return settings.radarr_hidden_root_folders
        return settings.sonarr_hidden_root_folders

    @staticmethod
    async def _fetch_record(
        client: RadarrClient | SonarrClient, media_type: str, external_id: int
    ) -> dict[str, Any]:
        if media_type == "movie":
            return await client.get_movie(external_id)  # type: ignore[union-attr]
        return await client.get_series(external_id)  # type: ignore[union-attr]

    @staticmethod
    async def _fetch_queue(
        client: RadarrClient | SonarrClient,
        media_type: str,
        *,
        external_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if media_type == "movie":
            return await client.get_queue(movie_id=external_id)  # type: ignore[union-attr]
        return await client.get_queue(series_id=external_id)  # type: ignore[union-attr]

    @staticmethod
    def _resolve_status(
        media_type: str,
        record: dict[str, Any],
        *,
        queue_records: Sequence[dict[str, Any]] = (),
        commands: Sequence[dict[str, Any]] = (),
        recent_grab: bool = False,
        refresh_finished: bool = True,
    ) -> MediaStatusInfo:
        if media_type == "movie":
            return resolve_movie_status(
                record,
                queue_records=queue_records,
                commands=commands,
                recent_grab=recent_grab,
            )
        return resolve_series_status(
            record,
            queue_records=queue_records,
            commands=commands,
            recent_grab=recent_grab,
            refresh_finished=refresh_finished,
        )

    # --- /media allow|revoke|list|requests ---------------------------------

    @group.command(name="allow", description="Let a user run /request_movie and /request_tv")
    @app_commands.describe(user="The user to grant access to")
    async def allow(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(
                "Only the bot owner can change who is allowed to request media.", ephemeral=True
            )
            return
        async with self.bot.database.sessions.begin() as session:
            await media_db.allow_user(
                session, user_id=user.id, username=str(user), added_by=interaction.user.id
            )
        await interaction.response.send_message(
            f"{user.mention} can now request movies and TV shows."
        )

    @group.command(name="revoke", description="Remove a user's ability to request media")
    @app_commands.describe(user="The user to remove access from")
    async def revoke(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(
                "Only the bot owner can change who is allowed to request media.", ephemeral=True
            )
            return
        async with self.bot.database.sessions.begin() as session:
            removed = await media_db.revoke_user(session, user_id=user.id)
        if removed:
            await interaction.response.send_message(f"{user.mention} can no longer request media.")
        else:
            await interaction.response.send_message(
                f"{user.mention} wasn't on the list.", ephemeral=True
            )

    @group.command(name="list", description="Show who can request movies and TV shows")
    async def list_allowed(self, interaction: discord.Interaction) -> None:
        if not self._is_owner(interaction):
            await interaction.response.send_message(
                "Only the bot owner can view the media request allowlist.", ephemeral=True
            )
            return
        async with self.bot.database.sessions() as session:
            entries = await media_db.list_allowed(session)
        if not entries:
            await interaction.response.send_message("Nobody is on the list yet.", ephemeral=True)
            return
        lines = [f"- {entry.username or entry.user_id} (<@{entry.user_id}>)" for entry in entries]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @group.command(
        name="requests",
        description="Show pending media requests Shadow Bot is working on",
    )
    async def requests_status(self, interaction: discord.Interaction) -> None:
        is_owner = self._is_owner(interaction)
        if not is_owner:
            async with self.bot.database.sessions() as session:
                allowed = await media_db.is_allowed(session, interaction.user.id)
            if not allowed:
                await interaction.response.send_message(
                    "You're not on the list of people who can view media requests.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(ephemeral=True, thinking=True)
        rows, unchecked_count = await self._collect_pending_request_rows(is_owner=is_owner)

        if not rows and unchecked_count == 0:
            await interaction.followup.send(
                "Shadow Bot isn't currently working on any media requests.", ephemeral=True
            )
            return
        if not rows and unchecked_count > 0:
            await interaction.followup.send(
                f"{unchecked_count} pending request(s) couldn't be checked right now. "
                "Try again in a moment.",
                ephemeral=True,
            )
            return

        embed, window = self._build_requests_embed(rows, unchecked_count=unchecked_count, page=1)
        if window.total_pages > 1:
            view = MediaRequestsPagerView(
                self,
                viewer_id=interaction.user.id,
                is_owner=is_owner,
                rows=rows,
                unchecked_count=unchecked_count,
                window=window,
            )
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)

    async def _collect_pending_request_rows(
        self, *, is_owner: bool
    ) -> tuple[list[RequestRow], int]:
        async with self.bot.database.sessions() as session:
            pending = list(await media_db.pending_requests(session))
            usernames = await media_db.allowlist_usernames(session) if is_owner else {}

        if not pending:
            return [], 0

        def _make_row(req: MediaRequest, status: MediaStatusInfo) -> RequestRow:
            return RequestRow(
                title=req.title,
                year=req.year,
                media_type=req.media_type,
                status=status,
                created_at=req.created_at,
                requester_id=req.requested_by if is_owner else None,
                requester_name=usernames.get(req.requested_by) if is_owner else None,
            )

        grouped: dict[str, list[MediaRequest]] = {"movie": [], "tv": []}
        for req in pending:
            grouped.setdefault(req.media_type, []).append(req)

        rows: list[RequestRow] = []
        unchecked_count = 0

        for media_type, reqs in grouped.items():
            if not reqs:
                continue
            hidden = self._hidden_folders_for(media_type)
            if not self._arr_configured(media_type):
                if hidden:
                    unchecked_count += len(reqs)
                else:
                    rows.extend(
                        _make_row(req, MediaStatusInfo(state=MediaState.UNAVAILABLE))
                        for req in reqs
                    )
                continue

            client = self._client_for(media_type)
            try:
                queue = await self._fetch_queue(client, media_type)
            except (ArrError, aiohttp.ClientError, TimeoutError):
                LOGGER.warning("Could not reach %s queue for /media requests", media_type)
                if hidden:
                    unchecked_count += len(reqs)
                else:
                    rows.extend(
                        _make_row(req, MediaStatusInfo(state=MediaState.UNAVAILABLE))
                        for req in reqs
                    )
                continue

            commands_ok = True
            try:
                commands_list = await client.get_commands()
            except (ArrError, aiohttp.ClientError, TimeoutError):
                LOGGER.warning("Could not reach %s commands for /media requests", media_type)
                commands_list = []
                commands_ok = False

            semaphore = asyncio.Semaphore(ARR_CONCURRENCY)

            async def _inspect(
                req: MediaRequest,
                *,
                _client: RadarrClient | SonarrClient = client,
                _media_type: str = media_type,
                _hidden: frozenset[str] = hidden,
                _queue: list[dict[str, Any]] = queue,
                _commands: list[dict[str, Any]] = commands_list,
                _commands_ok: bool = commands_ok,
                _semaphore: asyncio.Semaphore = semaphore,
            ) -> RequestRow | str:
                async with _semaphore:
                    try:
                        record = await self._fetch_record(_client, _media_type, req.external_id)
                    except ArrNotFoundError:
                        if _hidden:
                            return "unchecked"
                        return _make_row(req, MediaStatusInfo(state=MediaState.REMOVED))
                    except (ArrError, aiohttp.ClientError, TimeoutError):
                        LOGGER.warning(
                            "Could not fetch %s record %s for /media requests",
                            _media_type,
                            req.external_id,
                        )
                        if _hidden:
                            return "unchecked"
                        return _make_row(req, MediaStatusInfo(state=MediaState.UNAVAILABLE))

                    if record_is_in_hidden_folder(record, _hidden):
                        return "hidden"

                    if not record_matches_request_ids(
                        record,
                        media_type=req.media_type,
                        tmdb_id=req.tmdb_id,
                        tvdb_id=req.tvdb_id,
                    ):
                        if _hidden:
                            return "unchecked"
                        return _make_row(req, MediaStatusInfo(state=MediaState.REMOVED))

                    status = self._resolve_status(
                        _media_type,
                        record,
                        queue_records=_queue,
                        commands=_commands,
                    )
                    if status.state is MediaState.NOT_FOUND:
                        if not _commands_ok:
                            status = MediaStatusInfo(
                                state=MediaState.UNAVAILABLE,
                                episode_file_count=status.episode_file_count,
                                episode_count=status.episode_count,
                            )
                        else:
                            age = (datetime.now(UTC) - req.created_at).total_seconds()
                            if age < RECENT_GRAB_WINDOW_SECONDS:
                                try:
                                    history = await _client.get_grabbed_history(req.external_id)
                                except (ArrError, aiohttp.ClientError, TimeoutError):
                                    LOGGER.warning(
                                        "Could not fetch %s grab history for external_id=%s "
                                        "in /media requests",
                                        _media_type,
                                        req.external_id,
                                    )
                                    status = MediaStatusInfo(
                                        state=MediaState.UNAVAILABLE,
                                        episode_file_count=status.episode_file_count,
                                        episode_count=status.episode_count,
                                    )
                                else:
                                    if has_recent_grab(history, since=req.created_at):
                                        status = self._resolve_status(
                                            _media_type,
                                            record,
                                            queue_records=_queue,
                                            commands=_commands,
                                            recent_grab=True,
                                        )
                    return _make_row(req, status)

            results = await asyncio.gather(*(_inspect(req) for req in reqs))
            for item in results:
                if isinstance(item, RequestRow):
                    rows.append(item)
                elif item == "unchecked":
                    unchecked_count += 1

        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows, unchecked_count

    @staticmethod
    def _build_requests_embed(
        rows: Sequence[RequestRow], *, unchecked_count: int, page: int
    ) -> tuple[discord.Embed, PageWindow]:
        window = compute_page(page, len(rows), page_size=REQUESTS_PAGE_SIZE)
        page_rows = rows[window.offset : window.offset + window.limit]

        note = (
            f"*{unchecked_count} request(s) couldn't be checked right now.*"
            if unchecked_count > 0
            else ""
        )
        reserved = (len(note) + 2) if note else 0

        blocks: list[str] = []
        used = 0
        for row in page_rows:
            block = format_request_row(row)
            sep = 2 if blocks else 0
            if used + sep + len(block) + reserved > _EMBED_DESCRIPTION_LIMIT:
                if not blocks:
                    available = max(0, _EMBED_DESCRIPTION_LIMIT - reserved - 1)
                    blocks.append(block[:available] + "\u2026")
                break
            blocks.append(block)
            used += sep + len(block)

        description = "\n\n".join(blocks)
        if note:
            description = f"{description}\n\n{note}" if description else note

        embed = discord.Embed(
            title="Pending media requests",
            description=description,
            color=discord.Color.blurple(),
        )
        embed.set_footer(
            text=(
                f"Page {window.page} of {window.total_pages} "
                f"\u2022 {window.total_items} active request(s)"
            )
        )
        return embed, window

    # --- /media channel set|clear|show -------------------------------------

    @channel_group.command(name="set", description="Set the channel where media notifications post")
    @app_commands.describe(channel="The text channel for media requests and download notifications")
    async def set_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        if not await self._can_configure_channel(interaction):
            await interaction.response.send_message(
                "You need the **Manage settings** capability (or be the server/media owner) "
                "to configure the media channel.",
                ephemeral=True,
            )
            return
        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            await media_db.set_media_channel(session, interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"Media messages will now post to {channel.mention}.",
            ephemeral=True,
        )

    @channel_group.command(name="clear", description="Clear this server's media broadcast channel")
    async def clear_channel(self, interaction: discord.Interaction) -> None:
        if not await self._can_configure_channel(interaction):
            await interaction.response.send_message(
                "You need the **Manage settings** capability (or be the server/media owner) "
                "to configure the media channel.",
                ephemeral=True,
            )
            return
        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            await media_db.set_media_channel(session, interaction.guild_id, None)
        await interaction.response.send_message(
            "Media channel cleared. Download notifications will post to whichever "
            "channel the request was made in.",
            ephemeral=True,
        )

    @channel_group.command(name="show", description="Show this server's media broadcast channel")
    async def show_channel(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            channel_id = await media_db.get_media_channel(session, interaction.guild_id)
        if channel_id:
            await interaction.response.send_message(
                f"Media messages post to <#{channel_id}>.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "No dedicated media channel is set. Notifications post to whichever "
                "channel the request was made in.",
                ephemeral=True,
            )

    # --- /request_movie, /request_tv ---------------------------------------

    @app_commands.command(name="request_movie", description="Search for and request a movie")
    @app_commands.describe(title="What to search for")
    @app_commands.guild_only()
    async def request_movie(self, interaction: discord.Interaction, title: str) -> None:
        await self._search(interaction, title, media_type="movie")

    @app_commands.command(name="request_tv", description="Search for and request a TV show")
    @app_commands.describe(title="What to search for")
    @app_commands.guild_only()
    async def request_tv(self, interaction: discord.Interaction, title: str) -> None:
        await self._search(interaction, title, media_type="tv")

    async def _search(
        self, interaction: discord.Interaction, title: str, *, media_type: str
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Media requests can only be made inside a server.", ephemeral=True
            )
            return

        async with self.bot.database.sessions() as session:
            allowed = await media_db.is_allowed(session, interaction.user.id)
        if not allowed:
            await interaction.response.send_message(
                "You're not on the list of people who can request movies or TV shows.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            client = self._client_for(media_type)
            candidates = await client.search(title)
        except MediaSearchError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception:
            LOGGER.exception("Media search failed for %r (%s)", title, media_type)
            await interaction.followup.send(
                "That search failed. Try again in a moment.", ephemeral=True
            )
            return

        # A title already sitting in a hidden root folder (e.g. a private
        # library) is dropped entirely before anything is shown — not left
        # visible as "already in library". Whoever is searching should not be
        # able to tell it exists at all.
        hidden = self._hidden_folders_for(media_type)
        top_candidates = filter_hidden_root_folders(candidates, hidden)[:MAX_RESULTS]
        safe_query = escape_markdown(title)

        if not top_candidates:
            await interaction.followup.send(f"No results for **{safe_query}**.", ephemeral=True)
            return

        commands_list: list[dict[str, Any]] = []
        queue: list[dict[str, Any]] = []
        commands_ok = True
        queue_ok = True
        if any(c.external_id > 0 for c in top_candidates):
            try:
                commands_list = await client.get_commands()
            except (ArrError, aiohttp.ClientError, TimeoutError):
                LOGGER.warning("Could not fetch %s commands during search", media_type)
                commands_ok = False
            try:
                queue = await self._fetch_queue(client, media_type)
            except (ArrError, aiohttp.ClientError, TimeoutError):
                LOGGER.warning("Could not fetch %s queue during search", media_type)
                queue_ok = False

        semaphore = asyncio.Semaphore(ARR_CONCURRENCY)

        async def _enrich(
            candidate: MediaCandidate,
        ) -> tuple[MediaCandidate, MediaStatusInfo] | None:
            if candidate.external_id <= 0:
                return candidate, MediaStatusInfo(state=MediaState.NOT_IN_LIBRARY)
            async with semaphore:
                try:
                    record = await self._fetch_record(client, media_type, candidate.external_id)
                except (ArrError, aiohttp.ClientError, TimeoutError):
                    LOGGER.warning(
                        "Could not fetch live %s status for external_id=%s during search",
                        media_type,
                        candidate.external_id,
                    )
                    if hidden:
                        return None
                    return candidate, MediaStatusInfo(state=MediaState.UNAVAILABLE)
            if record_is_in_hidden_folder(record, hidden):
                return None
            status = self._resolve_status(
                media_type,
                record,
                queue_records=queue,
                commands=commands_list,
            )
            if not (commands_ok and queue_ok) and status.state in {
                MediaState.NOT_FOUND,
                MediaState.UNRELEASED,
                MediaState.NOT_MONITORED,
            }:
                status = MediaStatusInfo(state=MediaState.UNAVAILABLE)
            return candidate, status

        enriched = await asyncio.gather(*(_enrich(c) for c in top_candidates))
        shown = [item for item in enriched if item is not None]
        if not shown:
            await interaction.followup.send(f"No results for **{safe_query}**.", ephemeral=True)
            return

        shown_candidates = [c for c, _status in shown]
        shown_statuses = [status for _c, status in shown]
        embeds = []
        for candidate, status in shown:
            embed = discord.Embed(
                title=candidate.display_title,
                url=candidate.imdb_url,
                color=_status_embed_color(status.state),
            )
            if candidate.poster_url:
                embed.set_thumbnail(url=candidate.poster_url)
            embed.description = format_search_status(status, media_type)
            embeds.append(embed)

        view = ResultView(self, shown_candidates, media_type, statuses=shown_statuses)
        search_msg = await interaction.followup.send(
            content=f"Results for **{safe_query}** — pick one:",
            embeds=embeds,
            view=view,
            ephemeral=True,
            wait=True,
        )
        search_msg_id = getattr(search_msg, "id", None)
        if isinstance(search_msg_id, int):
            view.bind_search_message(interaction, search_msg_id)

    async def _lookup_existing_after_400(
        self,
        client: RadarrClient | SonarrClient,
        candidate: MediaCandidate,
        *,
        media_type: str,
        hidden: frozenset[str],
    ) -> MediaStatusInfo | None:
        target_id = candidate.tmdb_id if media_type == "movie" else candidate.tvdb_id
        if target_id is None:
            return None
        try:
            results = await client.search(candidate.title)
        except (ArrError, aiohttp.ClientError, TimeoutError):
            return None

        match = next(
            (
                item
                for item in results
                if item.external_id > 0
                and (item.tmdb_id if media_type == "movie" else item.tvdb_id) == target_id
            ),
            None,
        )
        if match is None:
            return None
        if not filter_hidden_root_folders([match], hidden):
            return None

        try:
            record = await self._fetch_record(client, media_type, match.external_id)
        except (ArrError, aiohttp.ClientError, TimeoutError):
            if hidden:
                return None
            return MediaStatusInfo(state=MediaState.UNAVAILABLE)

        if record_is_in_hidden_folder(record, hidden):
            return None

        commands_list: list[dict[str, Any]] = []
        queue: list[dict[str, Any]] = []
        commands_ok = True
        queue_ok = True
        try:
            commands_list = await client.get_commands()
        except (ArrError, aiohttp.ClientError, TimeoutError):
            LOGGER.warning("Could not fetch %s commands after 400 re-check", media_type)
            commands_ok = False
        try:
            queue = await self._fetch_queue(client, media_type, external_id=match.external_id)
        except (ArrError, aiohttp.ClientError, TimeoutError):
            LOGGER.warning("Could not fetch %s queue after 400 re-check", media_type)
            queue_ok = False

        status = self._resolve_status(
            media_type,
            record,
            queue_records=queue,
            commands=commands_list,
        )
        if not (commands_ok and queue_ok) and status.state in {
            MediaState.NOT_FOUND,
            MediaState.UNRELEASED,
            MediaState.NOT_MONITORED,
        }:
            return MediaStatusInfo(state=MediaState.UNAVAILABLE)
        return status

    async def handle_selection(
        self,
        interaction: discord.Interaction,
        candidate: MediaCandidate,
        media_type: str,
        *,
        source_view: discord.ui.View | None = None,
    ) -> bool:
        """Handle a search result button press.

        Returns True when the candidate button should remain claimed/disabled
        (success, confirmed existing 400, or ambiguous timeout/error), or False
        when a definite pre-add/non-ambiguous failure occurred and retry is safe.
        """
        del source_view
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Media requests can only be made inside a server.", ephemeral=True
            )
            return False

        async with self.bot.database.sessions() as session:
            allowed = await media_db.is_allowed(session, interaction.user.id)
        if not allowed:
            await interaction.response.send_message(
                "You're no longer on the list of people who can request media.", ephemeral=True
            )
            return False

        safe_title = escape_markdown(candidate.display_title)
        await interaction.response.send_message(
            f"\U0001f4e5 Making the request for **{safe_title}**\u2026",
            ephemeral=True,
        )
        requested_at = datetime.now(UTC)

        settings = self.bot.settings
        hidden = self._hidden_folders_for(media_type)
        configured_root = (
            settings.radarr_root_folder if media_type == "movie" else settings.sonarr_root_folder
        )
        configured_profile = (
            settings.radarr_quality_profile_id
            if media_type == "movie"
            else settings.sonarr_quality_profile_id
        )
        if (
            hidden
            and configured_root
            and configured_root.strip()
            and record_is_in_hidden_folder({"rootFolderPath": configured_root}, hidden)
        ):
            LOGGER.error(
                "Refusing to add %s (%s) to configured hidden root folder %r",
                candidate.title,
                media_type,
                configured_root,
            )
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return False

        try:
            client = self._client_for(media_type)
            if configured_profile is None:
                effective_profile = await client.default_quality_profile_id(None)
            else:
                effective_profile = configured_profile
            if configured_root is None:
                effective_root = await client.default_root_folder(None, hidden_root_folders=hidden)
            else:
                effective_root = configured_root
        except Exception:
            LOGGER.exception(
                "Could not resolve target profile/root folder for %s (%s)",
                candidate.title,
                media_type,
            )
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return False

        if hidden and record_is_in_hidden_folder({"rootFolderPath": effective_root}, hidden):
            LOGGER.error(
                "Refusing to add %s (%s) to hidden root folder %r",
                candidate.title,
                media_type,
                effective_root,
            )
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return False

        try:
            added = await client.add(
                candidate,
                quality_profile_id=effective_profile,
                root_folder=effective_root,
            )
        except ArrBadRequestError:
            existing_status = await self._lookup_existing_after_400(
                client, candidate, media_type=media_type, hidden=hidden
            )
            if existing_status is not None:
                await _safe_edit_original(
                    interaction,
                    content=(
                        f"**{safe_title}** is already requested — "
                        f"{format_search_status(existing_status, media_type)}"
                    ),
                )
                return True
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return False
        except (TimeoutError, aiohttp.ClientError, ArrGatewayTimeoutError):
            LOGGER.warning("Adding %s (%s) was interrupted", candidate.title, media_type)
            await _safe_edit_original(interaction, content=_AMBIGUOUS_ADD_FAILURE)
            return True
        except (ArrError, MediaSearchError):
            LOGGER.exception("Adding %s (%s) failed", candidate.title, media_type)
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return False
        except Exception:
            LOGGER.exception("Adding %s (%s) failed unexpectedly", candidate.title, media_type)
            await _safe_edit_original(interaction, content=_GENERIC_ADD_FAILURE)
            return True

        try:
            is_hidden_dest = bool(hidden) and record_is_in_hidden_folder(added, hidden)
            external_id = int(added["id"])
            async with self.bot.database.sessions.begin() as session:
                await media_db.create_request(
                    session,
                    guild_id=interaction.guild_id,
                    channel_id=interaction.channel_id,
                    requested_by=interaction.user.id,
                    media_type=media_type,
                    external_id=external_id,
                    tmdb_id=candidate.tmdb_id,
                    tvdb_id=candidate.tvdb_id,
                    imdb_id=candidate.imdb_id,
                    title=candidate.title,
                    year=candidate.year,
                )
                if not is_hidden_dest:
                    await logging_db.record_bot_audit_event(
                        session,
                        interaction.guild_id,
                        event_type="media_requested",
                        actor_user_id=interaction.user.id,
                        details={
                            "media_type": media_type,
                            "title": candidate.title,
                            "year": candidate.year,
                            "actor_user_id": str(interaction.user.id),
                        },
                    )
        except Exception:
            LOGGER.exception(
                "Request for %s (%s) reached Arr, but DB recording failed",
                candidate.title,
                media_type,
            )
            await _safe_edit_original(interaction, content=_DB_RECORD_FAILURE)
            return True

        if is_hidden_dest:
            LOGGER.warning(
                "Added %s (%s, external_id=%s) landed in a hidden root folder; suppressing notices",
                candidate.title,
                media_type,
                external_id,
            )
            await _safe_edit_original(
                interaction,
                content=f"Requested **{safe_title}**.",
            )
            return True

        server_channel = await self._guild_media_channel(interaction.guild_id)
        kind = "movie" if media_type == "movie" else "TV show"
        notice = f"\U0001f4e5 {interaction.user.mention} requested the {kind} **{safe_title}**."

        if server_channel is not None:
            try:
                await server_channel.send(notice, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                LOGGER.warning(
                    "Could not post media request notice to server channel %s", server_channel.id
                )

        channel = await self._log_channel(interaction.guild_id)
        if channel is not None and (server_channel is None or channel.id != server_channel.id):
            try:
                await channel.send(notice, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                LOGGER.warning("Could not post media request notice to global log")

        dest = f"<#{server_channel.id}>" if server_channel is not None else "this channel"
        await _safe_edit_original(
            interaction,
            content=(
                f"\U0001f50e Requested **{safe_title}** — searching indexers now\u2026 "
                f"I'll post in {dest} once it's downloaded."
            ),
        )

        await self._followup_request_status(
            interaction,
            client=client,
            candidate=candidate,
            media_type=media_type,
            external_id=external_id,
            requested_at=requested_at,
            dest=dest,
        )
        return True

    async def _followup_request_status(
        self,
        interaction: discord.Interaction,
        *,
        client: RadarrClient | SonarrClient,
        candidate: MediaCandidate,
        media_type: str,
        external_id: int,
        requested_at: datetime,
        dest: str,
    ) -> None:
        safe_title = escape_markdown(candidate.display_title)
        deadline = time.monotonic() + FOLLOWUP_MAX_SECONDS
        poll_deadline = deadline - min(FOLLOWUP_EDIT_RESERVE_SECONDS, FOLLOWUP_MAX_SECONDS * 0.25)

        async def _edit_within_deadline(content: str) -> None:
            timeout = max(0.05, deadline - time.monotonic())
            try:
                await asyncio.wait_for(
                    _safe_edit_original(interaction, content=content), timeout=timeout
                )
            except TimeoutError:
                LOGGER.debug(
                    "Timed out editing original ephemeral response for user %s",
                    interaction.user.id,
                )

        for delay in FOLLOWUP_POLL_INTERVALS:
            remaining = poll_deadline - time.monotonic()
            if remaining <= 0:
                break
            if delay > 0:
                await asyncio.sleep(min(delay, remaining))
            remaining = poll_deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                # Strict read order: commands first, then queue, then record.
                commands_list = await asyncio.wait_for(client.get_commands(), timeout=remaining)
                remaining = poll_deadline - time.monotonic()
                if remaining <= 0:
                    break
                queue = await asyncio.wait_for(
                    self._fetch_queue(client, media_type, external_id=external_id),
                    timeout=remaining,
                )
                remaining = poll_deadline - time.monotonic()
                if remaining <= 0:
                    break
                record = await asyncio.wait_for(
                    self._fetch_record(client, media_type, external_id),
                    timeout=remaining,
                )
            except ArrNotFoundError:
                LOGGER.warning(
                    "Newly added %s external_id=%s returned 404 during follow-up",
                    media_type,
                    external_id,
                )
                return
            except (ArrError, aiohttp.ClientError, TimeoutError):
                LOGGER.debug(
                    "Follow-up status check failed for %s external_id=%s",
                    media_type,
                    external_id,
                )
                continue

            search_done = has_completed_search_command(
                commands_list,
                media_type=media_type,
                external_id=external_id,
                since=requested_at,
            )
            status = self._resolve_status(
                media_type,
                record,
                queue_records=queue,
                commands=commands_list,
                refresh_finished=search_done,
            )

            if status.state is MediaState.IN_LIBRARY:
                await _edit_within_deadline(
                    f"\u2705 **{safe_title}** — {format_request_status(status, media_type)}"
                )
                return

            if status.state in {
                MediaState.DOWNLOADING,
                MediaState.IMPORT_PENDING,
                MediaState.QUEUED,
                MediaState.STALLED,
                MediaState.UNRELEASED,
                MediaState.NOT_MONITORED,
            }:
                await _edit_within_deadline(
                    f"Requested **{safe_title}** — "
                    f"{format_request_status(status, media_type)}\n"
                    f"I'll post in {dest} once it's downloaded. "
                    "Track progress anytime with `/media requests`."
                )
                return

            if status.state is MediaState.NOT_FOUND and search_done:
                remaining = poll_deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    history = await asyncio.wait_for(
                        client.get_grabbed_history(external_id),
                        timeout=remaining,
                    )
                except (ArrError, aiohttp.ClientError, TimeoutError):
                    LOGGER.warning(
                        "Could not fetch %s grab history for external_id=%s during follow-up",
                        media_type,
                        external_id,
                    )
                    continue
                if has_recent_grab(history, since=requested_at):
                    await _edit_within_deadline(
                        f"\u2705 Requested **{safe_title}** — found a release and queued it "
                        f"for download! I'll post in {dest} once it's downloaded. "
                        "Track it with `/media requests`."
                    )
                    return
                await _edit_within_deadline(
                    f"\u26a0\ufe0f Requested **{safe_title}** — search finished, but no "
                    "matching release was found yet. Radarr/Sonarr will keep watching for "
                    f"it, and I'll post in {dest} once it downloads. "
                    "Track status anytime with `/media requests`."
                )
                return

        await _edit_within_deadline(
            f"\U0001f50e Requested **{safe_title}** — still searching indexers in the "
            "background. Check `/media requests` in a minute for live status; "
            f"I'll post in {dest} once it's downloaded."
        )

    # --- Issue reports -------------------------------------------------------

    @app_commands.command(
        name="report_issue", description="Report a problem with something already in Plex"
    )
    @app_commands.describe(
        title="The movie or TV show title", issue="What's wrong with it, e.g. wrong audio language"
    )
    @app_commands.guild_only()
    async def report_issue(self, interaction: discord.Interaction, title: str, issue: str) -> None:
        async with self.bot.database.sessions() as session:
            allowed = await media_db.is_allowed(session, interaction.user.id)
        if not allowed:
            await interaction.response.send_message(
                "You're not on the list of people who can report media issues.", ephemeral=True
            )
            return

        assert interaction.guild_id is not None
        async with self.bot.database.sessions.begin() as session:
            matched = await media_db.find_request_by_title(session, title)
            await media_db.create_issue_report(
                session,
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                reported_by=interaction.user.id,
                title=title,
                description=issue,
                media_request_id=matched.id if matched else None,
            )
            await logging_db.record_bot_audit_event(
                session,
                interaction.guild_id,
                event_type="media_issue_reported",
                actor_user_id=interaction.user.id,
                details={
                    "title": title,
                    "issue": issue[:500],
                    "actor_user_id": str(interaction.user.id),
                },
            )

        await interaction.response.send_message(
            f"Reported an issue with **{title}**. Thanks — I've flagged it.", ephemeral=True
        )

        server_channel = await self._guild_media_channel(interaction.guild_id)
        lines = [
            f"\u26a0\ufe0f {interaction.user.mention} reported an issue with **{title}**:",
            issue,
        ]
        if matched is not None and matched.requested_by != interaction.user.id:
            lines.append(f"-# Originally requested by <@{matched.requested_by}>")
        report_text = "\n".join(lines)

        if server_channel is not None:
            try:
                await server_channel.send(
                    report_text, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                LOGGER.warning(
                    "Could not post issue report to server channel %s", server_channel.id
                )

        channel = await self._log_channel(interaction.guild_id)
        if channel is not None and (server_channel is None or channel.id != server_channel.id):
            try:
                await channel.send(report_text, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                LOGGER.warning("Could not post issue report to global log")

    async def _log_channel(self, guild_id: int | None = None) -> discord.abc.Messageable | None:
        """The dedicated channel for "who requested what" and issue-report
        notifications, if one is configured. Per-guild `guild_log_settings.media_log_channel_id`
        takes precedence when set (D5); otherwise falls back to global `MEDIA_LOG_CHANNEL_ID`.
        A missing/unreachable channel is not an error — requests and reports still work."""
        channel_id: int | None = None
        if guild_id is not None:
            audit_log = getattr(self.bot, "audit_log", None)
            if audit_log is not None:
                log_settings = await audit_log.get_settings(guild_id)
                channel_id = log_settings.media_log_channel_id
            else:
                async with self.bot.database.sessions() as session:
                    channel_id = await logging_db.get_media_log_channel_id(session, guild_id)
        if channel_id is None:
            channel_id = self.bot.settings.media_log_channel_id
        if channel_id is None:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                LOGGER.warning("Could not reach media log channel %s", channel_id)
                return None
        return channel

    # --- Background pacing ---------------------------------------------------

    @tasks.loop(hours=POLL_HOURS)
    async def poll(self) -> None:
        if not (self._arr_configured("movie") or self._arr_configured("tv")):
            return  # neither app configured — nothing to poll

        try:
            async with self.bot.database.sessions() as session:
                pending = list(await media_db.pending_requests(session))
        except Exception:
            LOGGER.exception("Could not look for pending media requests")
            return

        app_verified: dict[str, bool] = {}
        pending_404s: list[MediaRequest] = []

        for request in pending:
            try:
                checked = await self._check_one(request)
                if checked:
                    app_verified[request.media_type] = True
            except ArrNotFoundError:
                pending_404s.append(request)
            except Exception:
                LOGGER.exception("Failed to check media request %s", request.id)

        if not pending_404s:
            return

        by_type: dict[str, list[MediaRequest]] = {}
        for request in pending_404s:
            by_type.setdefault(request.media_type, []).append(request)

        for media_type, requests_404 in by_type.items():
            if not app_verified.get(media_type):
                try:
                    await self._client_for(media_type).get_system_status()
                except Exception:
                    LOGGER.warning(
                        "Skipping 404 failure marking for %s requests because %s status "
                        "check failed",
                        media_type,
                        media_type,
                    )
                    continue
                app_verified[media_type] = True

            for request in requests_404:
                try:
                    async with self.bot.database.sessions.begin() as session:
                        row = await session.get(MediaRequest, request.id)
                        if row is None or row.status != "pending":
                            continue
                        await media_db.mark_failed(session, row)
                    LOGGER.info(
                        "Marked media request %s (%s, external_id=%s) failed after 404",
                        request.id,
                        request.media_type,
                        request.external_id,
                    )
                except Exception:
                    LOGGER.exception("Failed to mark media request %s as failed", request.id)

    @poll.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_one(self, request: MediaRequest) -> bool:
        if not self._arr_configured(request.media_type):
            return False

        record = await self._fetch_record(
            self._client_for(request.media_type), request.media_type, request.external_id
        )
        if not record_matches_request_ids(
            record,
            media_type=request.media_type,
            tmdb_id=request.tmdb_id,
            tvdb_id=request.tvdb_id,
        ):
            LOGGER.warning(
                "Media request %s (%s, external_id=%s) provider ID mismatch; marking failed",
                request.id,
                request.media_type,
                request.external_id,
            )
            async with self.bot.database.sessions.begin() as session:
                row = await session.get(MediaRequest, request.id)
                if row is None or row.status != "pending":
                    return True
                await media_db.mark_failed(session, row)
            return True

        downloaded = (
            movie_is_downloaded(record)
            if request.media_type == "movie"
            else series_is_downloaded(record)
        )
        if not downloaded:
            return True

        is_hidden = record_is_in_hidden_folder(record, self._hidden_folders_for(request.media_type))

        async with self.bot.database.sessions.begin() as session:
            row = await session.get(MediaRequest, request.id)
            if row is None or row.status != "pending":
                return True
            await media_db.mark_downloaded(session, row)
            channel_id, requested_by, title = row.channel_id, row.requested_by, row.title
            media_channel_id = await media_db.get_media_channel(session, row.guild_id)
            if media_channel_id is not None:
                channel_id = media_channel_id

        if is_hidden:
            return True

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                LOGGER.warning("Could not reach channel %s to notify about %s", channel_id, title)
                return True
        try:
            safe_title = escape_markdown(title)
            await channel.send(
                f"<@{requested_by}> **{safe_title}** has finished downloading.",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    replied_user=False,
                    users=[discord.Object(id=requested_by)],
                ),
            )
        except discord.HTTPException:
            LOGGER.warning("Failed to send download notice to channel %s", channel_id)
        return True


async def setup(bot: EconomyBot) -> None:
    await bot.add_cog(MediaCog(bot))
