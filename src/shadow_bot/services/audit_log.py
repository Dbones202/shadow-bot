"""Audit & server-event delivery service: settings cache, channel posting, outbox, and purge."""

from __future__ import annotations

import io
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord
from sqlalchemy.exc import SQLAlchemyError

from shadow_bot.db import economy as economy_db
from shadow_bot.db import logging as logging_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.history import AuditRow
from shadow_bot.domain.logging import (
    DEFAULT_CURRENCY_STYLE,
    DEFAULT_ENABLED_CATEGORY_VALUES,
    OUTBOX_BATCH_SIZE,
    OUTBOX_MAX_ATTEMPTS,
    OUTBOX_MAX_BATCHES_PER_TICK,
    PURGE_BATCH_SIZE,
    SETTINGS_CACHE_TTL_SECONDS,
    LogCategory,
    LogEmbedSpec,
    MessageContentMode,
    build_bot_action_embed_spec,
    build_server_event_embed_spec,
    content_for_storage,
    is_category_enabled,
    is_channel_ignored,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)
_MAX_POSTED_MESSAGE_IDS = 10_000
_PG_FK_VIOLATION_SQLSTATE = "23503"

_COLOR_MAP: dict[str, discord.Color] = {
    "info": discord.Color.blurple(),
    "success": discord.Color.green(),
    "warning": discord.Color.orange(),
    "danger": discord.Color.red(),
    "muted": discord.Color.light_grey(),
}


@dataclass(frozen=True, slots=True)
class CachedLogSettings:
    """Immutable snapshot of a guild's logging settings for fast listener checks."""

    enabled_categories: frozenset[str]
    category_channels: dict[str, int]
    message_content_mode: MessageContentMode
    ignored_channel_ids: frozenset[int]
    media_log_channel_id: int | None

    @classmethod
    def defaults(cls) -> CachedLogSettings:
        return cls(
            enabled_categories=frozenset(DEFAULT_ENABLED_CATEGORY_VALUES),
            category_channels={},
            message_content_mode=MessageContentMode.DATABASE,
            ignored_channel_ids=frozenset(),
            media_log_channel_id=None,
        )


def _db_error_summary(exc: SQLAlchemyError) -> tuple[str, str | None]:
    """Return ``(exception_class_name, sqlstate)`` without formatting SQL parameters."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None)
    return type(exc).__name__, sqlstate


def _chunk_fallback_content(text: str, *, max_chars: int = 1900) -> list[str]:
    """Split text into <= ``max_chars`` chunks safe to wrap in a Markdown code block."""
    safe = text.replace("```", "`\u200b``")
    if not safe:
        return [""]
    return [safe[i : i + max_chars] for i in range(0, len(safe), max_chars)]


def embed_from_spec(spec: LogEmbedSpec) -> discord.Embed:
    """Convert a pure ``LogEmbedSpec`` into a ``discord.Embed``."""
    embed = discord.Embed(
        title=spec.title,
        description=spec.description,
        color=_COLOR_MAP.get(spec.color_kind, discord.Color.blurple()),
    )
    for name, value, inline in spec.fields:
        embed.add_field(name=name, value=value, inline=inline)
    if spec.footer:
        embed.set_footer(text=spec.footer)
    return embed


class AuditLogService:
    """Coordinates DB persistence, Discord log-channel delivery, outbox, and retention purge."""

    def __init__(self, bot: EconomyBot, *, cache_ttl: float = SETTINGS_CACHE_TTL_SECONDS) -> None:
        self.bot = bot
        self._cache_ttl = cache_ttl
        self._cache: dict[int, tuple[float, CachedLogSettings]] = {}
        self._cache_generation: dict[int, int] = {}
        self._ensured_guilds: set[int] = set()
        self._outbox_attempts: dict[uuid.UUID, int] = {}
        self._posted_log_message_ids: OrderedDict[int, None] = OrderedDict()

    def invalidate(self, guild_id: int) -> None:
        """Drop a guild's cached logging settings after a `/logging` mutation."""
        self._cache_generation[guild_id] = self._cache_generation.get(guild_id, 0) + 1
        self._cache.pop(guild_id, None)

    def forget_guild(self, guild_id: int) -> None:
        """Clear cached settings and parent-row state when the bot leaves a guild."""
        self._ensured_guilds.discard(guild_id)
        self.invalidate(guild_id)

    def _record_posted_message(self, message: Any) -> None:
        msg_id = getattr(message, "id", None)
        if not isinstance(msg_id, int):
            return
        self._posted_log_message_ids[msg_id] = None
        self._posted_log_message_ids.move_to_end(msg_id)
        while len(self._posted_log_message_ids) > _MAX_POSTED_MESSAGE_IDS:
            self._posted_log_message_ids.popitem(last=False)

    def is_own_log_message(self, message_id: int) -> bool:
        """Return True if ``message_id`` was recently posted by this bot to a log channel."""
        return message_id in self._posted_log_message_ids

    @staticmethod
    def _snapshot_from_row(row: Any) -> CachedLogSettings:
        if row is None:
            return CachedLogSettings.defaults()
        return CachedLogSettings(
            enabled_categories=frozenset(row.enabled_categories or ()),
            category_channels={k: int(v) for k, v in (row.category_channels or {}).items()},
            message_content_mode=MessageContentMode(row.message_content_mode),
            ignored_channel_ids=frozenset(int(cid) for cid in (row.ignored_channel_ids or ())),
            media_log_channel_id=(
                int(row.media_log_channel_id) if row.media_log_channel_id is not None else None
            ),
        )

    async def get_settings(self, guild_id: int) -> CachedLogSettings:
        """Read a guild's logging settings through a short-lived in-memory cache.

        On cache miss, gets or creates the ``guild_log_settings`` row so the first
        read or a disabled event also materializes the default configuration row.
        """
        now = time.monotonic()
        cached = self._cache.get(guild_id)
        if cached is not None and now < cached[0]:
            return cached[1]

        snapshot = CachedLogSettings.defaults()
        for _ in range(3):
            generation = self._cache_generation.get(guild_id, 0)
            async with self.bot.database.sessions.begin() as session:
                row = await logging_db.get_or_create_log_settings(session, guild_id)

            snapshot = self._snapshot_from_row(row)
            if self._cache_generation.get(guild_id, 0) == generation:
                self._ensured_guilds.add(guild_id)
                self._cache[guild_id] = (time.monotonic() + self._cache_ttl, snapshot)
                return snapshot
        return snapshot

    async def ensure_settings(self, guild_id: int) -> CachedLogSettings:
        """Fetch settings, creating the default ``guild_log_settings`` row on first use."""
        if guild_id not in self._ensured_guilds:
            self._cache.pop(guild_id, None)
        return await self.get_settings(guild_id)

    async def is_configured_log_channel(self, guild_id: int, channel_id: int | None) -> bool:
        """Return True if ``channel_id`` is a configured log channel for ``guild_id``."""
        if channel_id is None:
            return False
        try:
            settings = await self.get_settings(guild_id)
        except SQLAlchemyError as exc:
            err_name, sqlstate = _db_error_summary(exc)
            LOGGER.warning(
                "Failed to load log settings for guild=%s category=messages "
                "event_type=log_channel_check error=%s sqlstate=%s",
                guild_id,
                err_name,
                sqlstate,
            )
            return False
        return channel_id in settings.category_channels.values()

    async def _resolve_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _send_embed(self, channel_id: int, spec: LogEmbedSpec) -> bool:
        """Send an embed (and optional full-content attachment) without raising into callers."""
        channel = await self._resolve_channel(channel_id)
        if channel is None:
            LOGGER.warning("Audit log channel %s is unreachable or not messageable", channel_id)
            return False
        allowed = discord.AllowedMentions.none()
        embed = embed_from_spec(spec)
        if spec.attachment is None:
            try:
                msg = await channel.send(embed=embed, allowed_mentions=allowed)
                self._record_posted_message(msg)
                return True
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Failed to send audit log embed to channel %s: %s",
                    channel_id,
                    type(exc).__name__,
                )
                return False

        file_obj = discord.File(
            io.BytesIO(spec.attachment.content.encode("utf-8")),
            filename=spec.attachment.filename,
        )
        try:
            msg = await channel.send(embed=embed, file=file_obj, allowed_mentions=allowed)
            self._record_posted_message(msg)
            return True
        except discord.HTTPException as exc:
            LOGGER.warning(
                "Failed to upload audit log attachment to channel %s (%s); "
                "falling back to chunked messages",
                channel_id,
                type(exc).__name__,
            )

        try:
            msg = await channel.send(embed=embed, allowed_mentions=allowed)
            self._record_posted_message(msg)
            for chunk in _chunk_fallback_content(spec.attachment.content):
                part_msg = await channel.send(f"```\n{chunk}\n```", allowed_mentions=allowed)
                self._record_posted_message(part_msg)
            return True
        except discord.HTTPException as exc:
            LOGGER.warning(
                "Failed to send fallback audit log messages to channel %s: %s",
                channel_id,
                type(exc).__name__,
            )
            return False

    async def record_server_event(
        self,
        guild: discord.Guild,
        category: LogCategory | str,
        event_type: str,
        *,
        actor_id: int | None = None,
        subject_id: int | None = None,
        channel_id: int | None = None,
        details: dict[str, Any] | None = None,
        content: dict[str, Any] | None = None,
    ) -> bool:
        """Persist a server event (if enabled & not ignored) and post it to its log channel."""
        cat = category if isinstance(category, LogCategory) else LogCategory(category)
        try:
            settings = await self.get_settings(guild.id)
        except SQLAlchemyError as exc:
            err_name, sqlstate = _db_error_summary(exc)
            LOGGER.warning(
                "Failed to load log settings for guild=%s category=%s event_type=%s "
                "error=%s sqlstate=%s",
                guild.id,
                cat.value,
                event_type,
                err_name,
                sqlstate,
            )
            return False

        if not is_category_enabled(cat, settings.enabled_categories):
            return False
        if is_channel_ignored(channel_id, settings.ignored_channel_ids):
            return False

        event_details = dict(details or {})
        # D2 is decided by the committed mode read inside the insert transaction, never by
        # the cache: a stale snapshot (or another process's cache) must not store text.
        # Only run the FOR SHARE read when there is actually content to gate — non-message
        # events (members, moderation, server, voice, or content=None) always store None.
        content_mode = settings.message_content_mode

        for attempt in range(2):
            needs_ensure = guild.id not in self._ensured_guilds
            try:
                async with self.bot.database.sessions.begin() as session:
                    if needs_ensure:
                        await logging_db.get_or_create_log_settings(session, guild.id)
                    if content is not None:
                        committed_mode = await logging_db.read_content_mode_for_insert(
                            session, guild.id
                        )
                        content_mode = committed_mode or settings.message_content_mode
                        stored_content = content_for_storage(content_mode, content)
                    else:
                        stored_content = None
                    await logging_db.insert_server_log_event(
                        session,
                        guild.id,
                        category=cat,
                        event_type=event_type,
                        actor_user_id=actor_id,
                        subject_user_id=subject_id,
                        channel_id=channel_id,
                        details=event_details,
                        content=stored_content,
                        ensure_parent=False,
                    )
                if needs_ensure:
                    self._ensured_guilds.add(guild.id)
                break
            except SQLAlchemyError as exc:
                err_name, sqlstate = _db_error_summary(exc)
                if attempt == 0 and sqlstate == _PG_FK_VIOLATION_SQLSTATE:
                    self._ensured_guilds.discard(guild.id)
                    continue
                LOGGER.warning(
                    "Failed to persist server event guild=%s category=%s event_type=%s "
                    "error=%s sqlstate=%s",
                    guild.id,
                    cat.value,
                    event_type,
                    err_name,
                    sqlstate,
                )
                return False

        target_channel_id = settings.category_channels.get(cat.value)
        if target_channel_id is not None:
            spec = build_server_event_embed_spec(
                category=cat,
                event_type=event_type,
                actor_user_id=actor_id,
                subject_user_id=subject_id,
                channel_id=channel_id,
                details=event_details,
                content=content,
                content_mode=content_mode,
            )
            await self._send_embed(target_channel_id, spec)

        return True

    async def _flush_one_outbox_batch(self, *, batch_size: int) -> tuple[int, int]:
        """Claim and deliver one batch, marking each event posted in its own short transaction.

        Delivery is at-least-once: each event is marked ``posted_at`` immediately after its
        Discord send succeeds, so a crash mid-batch replays at most the single post in flight.
        Returns ``(claimed_count, marked_count)``.
        """
        async with self.bot.database.sessions.begin() as session:
            claimed = await logging_db.claim_unposted_audit_events(session, limit=batch_size)
            if not claimed:
                return 0, 0

            styles: dict[int, CurrencyStyle] = {}
            items: list[tuple[uuid.UUID, int, AuditRow, datetime | None]] = []
            for event, actor_uid, subject_uid in claimed:
                if event.guild_id not in styles:
                    guild_settings = await economy_db.get_settings(session, event.guild_id)
                    styles[event.guild_id] = (
                        CurrencyStyle.from_settings(guild_settings)
                        if guild_settings is not None
                        else DEFAULT_CURRENCY_STYLE
                    )
                items.append(
                    (
                        event.id,
                        event.guild_id,
                        AuditRow(
                            event_type=event.event_type,
                            succeeded=event.succeeded,
                            details=dict(event.details or {}),
                            created_at=event.created_at,
                            actor_user_id=actor_uid,
                            subject_user_id=subject_uid,
                        ),
                        getattr(event, "outbox_claimed_until", None),
                    )
                )

        marked_count = 0
        no_channel_ids: list[uuid.UUID] = []

        for event_id, guild_id, row, claimed_until in items:
            settings = await self.get_settings(guild_id)
            channel_id = (
                settings.category_channels.get(LogCategory.BOT_ACTIONS.value)
                if is_category_enabled(LogCategory.BOT_ACTIONS, settings.enabled_categories)
                else None
            )
            if channel_id is None:
                no_channel_ids.append(event_id)
                self._outbox_attempts.pop(event_id, None)
                continue

            # Re-verify (and extend) our lease right before sending. If a slow earlier send
            # let it expire and another worker reclaimed or posted the event, skip it rather
            # than duplicating the post. Delivery stays at-least-once only for a send that
            # itself outlives the fresh lease.
            async with self.bot.database.sessions.begin() as lease_session:
                renewed = await logging_db.renew_audit_event_lease(
                    lease_session, event_id, claimed_until
                )
            if renewed is None:
                self._outbox_attempts.pop(event_id, None)
                continue

            spec = build_bot_action_embed_spec(row, styles[guild_id])
            sent = await self._send_embed(channel_id, spec)
            should_mark = False
            if sent:
                should_mark = True
                self._outbox_attempts.pop(event_id, None)
            else:
                attempts = self._outbox_attempts.get(event_id, 0) + 1
                self._outbox_attempts[event_id] = attempts
                if attempts >= OUTBOX_MAX_ATTEMPTS:
                    LOGGER.warning(
                        "Giving up on audit event %s for guild %s after %s failed attempts",
                        event_id,
                        guild_id,
                        attempts,
                    )
                    should_mark = True
                    self._outbox_attempts.pop(event_id, None)

            if should_mark:
                async with self.bot.database.sessions.begin() as mark_session:
                    await logging_db.mark_audit_events_posted(mark_session, [event_id])
                marked_count += 1

        if no_channel_ids:
            async with self.bot.database.sessions.begin() as mark_session:
                await logging_db.mark_audit_events_posted(mark_session, no_channel_ids)
            marked_count += len(no_channel_ids)

        return len(items), marked_count

    async def flush_outbox_batch(self, *, batch_size: int = OUTBOX_BATCH_SIZE) -> int:
        """Deliver one batch of unposted ``audit_events`` rows to configured guild log channels."""
        _claimed, marked = await self._flush_one_outbox_batch(batch_size=batch_size)
        return marked

    async def flush_outbox(
        self,
        *,
        batch_size: int = OUTBOX_BATCH_SIZE,
        max_batches: int = OUTBOX_MAX_BATCHES_PER_TICK,
    ) -> int:
        """Drain up to ``max_batches`` outbox batches in a single tick."""
        total_marked = 0
        for _ in range(max_batches):
            claimed, marked = await self._flush_one_outbox_batch(batch_size=batch_size)
            total_marked += marked
            if claimed == 0 or marked == 0 or claimed < batch_size:
                break
        return total_marked

    async def run_retention_purge(self, *, batch_size: int = PURGE_BATCH_SIZE) -> tuple[int, int]:
        """Purge expired server_log_events (15d), audit_events (365d), and closed tickets (365d)."""
        total_server = 0
        total_audit = 0
        total_tickets = 0
        while True:
            async with self.bot.database.sessions.begin() as session:
                del_server, del_audit = await logging_db.purge_expired_logs(
                    session, batch_size=batch_size
                )
                del_tickets = await tickets_db.purge_expired_closed_tickets(
                    session, batch_size=batch_size
                )
            total_server += del_server
            total_audit += del_audit
            total_tickets += del_tickets
            if del_server < batch_size and del_audit < batch_size and del_tickets < batch_size:
                break
        if total_server or total_audit or total_tickets:
            LOGGER.info(
                "Retention purge deleted %s server_log_events, %s audit_events, "
                "and %s closed tickets",
                total_server,
                total_audit,
                total_tickets,
            )
        return total_server, total_audit
