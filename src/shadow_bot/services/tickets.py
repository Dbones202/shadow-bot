"""Ticketing service: open/close workflows, transcripts, activity throttling, and recovery."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord

from shadow_bot.db import logging as logging_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.models import Ticket, TicketType
from shadow_bot.domain.tickets import (
    ACTIVITY_THROTTLE_SECONDS,
    CATEGORY_MAX_CHANNELS,
    CHANNEL_CREATE_TIMEOUT_SECONDS,
    CLOSE_REASON_MAX_LENGTH,
    INACTIVITY_WARN_FRACTION,
    MANAGER_ALLOW_PERMS,
    OPENER_ALLOW_PERMS,
    TRANSCRIPT_MAX_FILES_PER_MESSAGE,
    InactivityAction,
    ResolvedTicketRules,
    TicketMemberLimitError,
    TicketOverwritePlan,
    TicketStatus,
    TranscriptAttachment,
    TranscriptMessage,
    TranscriptSummarySpec,
    build_ticket_overwrite_plan,
    build_transcript_summary_spec,
    can_close_ticket,
    can_manage_ticket,
    can_open_ticket,
    compute_transcript_part_limit,
    evaluate_inactivity,
    format_ticket_channel_name,
    render_transcript_parts,
    resolve_rules,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)


class _MaxOpenExceededError(Exception):
    """Internal sentinel used to roll back a number allocation when max_open is hit."""


class _OpenPreconditionError(Exception):
    """Internal sentinel used to abort an open transaction with a user-facing message."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True, slots=True)
class TicketOpenResult:
    ok: bool
    message: str
    ticket_id: uuid.UUID | None = None
    channel: discord.TextChannel | None = None


@dataclass(frozen=True, slots=True)
class TicketCloseResult:
    ok: bool
    message: str
    transcript_url: str | None = None


@dataclass(frozen=True, slots=True)
class TicketMemberResult:
    ok: bool
    message: str


def bot_category_perm_errors(
    guild: discord.Guild, category: discord.CategoryChannel | None
) -> list[str]:
    """Return human-readable names of required bot permissions missing on ``category``."""
    me = guild.me
    if me is None:
        return []
    perms = category.permissions_for(me) if category is not None else me.guild_permissions
    missing: list[str] = []
    if not perms.manage_channels:
        missing.append("Manage Channels")
    if not perms.manage_roles:
        missing.append("Manage Roles")
    if not perms.attach_files:
        missing.append("Attach Files")
    return missing


def validate_transcript_channel(
    guild: discord.Guild,
    channel: Any,
    *,
    is_ticket_channel: bool = False,
) -> str | None:
    """Validate that ``channel`` is safe and writable for ticket transcripts.

    Returns an error message if invalid, or ``None`` if valid.
    """
    if channel is None:
        return "Could not reach the configured transcript channel."
    if is_ticket_channel:
        return "A ticket channel cannot be used as a transcript channel."

    permissions_for = getattr(channel, "permissions_for", None)
    if callable(permissions_for):
        default_role = getattr(guild, "default_role", None)
        if default_role is not None:
            everyone_perms = permissions_for(default_role)
            if getattr(everyone_perms, "view_channel", None) is True:
                return (
                    "The transcript channel cannot be visible to `@everyone`. "
                    "Make it private before using it for ticket transcripts."
                )
        me = getattr(guild, "me", None)
        if me is not None:
            bot_perms = permissions_for(me)
            missing = [
                label
                for attr, label in (
                    ("view_channel", "View Channel"),
                    ("send_messages", "Send Messages"),
                    ("attach_files", "Attach Files"),
                    ("embed_links", "Embed Links"),
                )
                if getattr(bot_perms, attr, None) is False
            ]
            if missing:
                return f"I am missing **{', '.join(missing)}** in the transcript channel."
    return None


def unmentionable_manage_roles(
    guild: discord.Guild, role_ids: Collection[int]
) -> list[discord.Role]:
    """Return manage roles that cannot be pinged (non-mentionable without Mention Everyone)."""
    me = getattr(guild, "me", None)
    if me is not None:
        guild_perms = getattr(me, "guild_permissions", None)
        if getattr(guild_perms, "mention_everyone", None) is True:
            return []
    result: list[discord.Role] = []
    for rid in role_ids:
        role = guild.get_role(rid)
        if role is not None and getattr(role, "mentionable", None) is False:
            result.append(role)
    return result


def build_discord_overwrites(
    guild: discord.Guild, plan: TicketOverwritePlan
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    """Convert a pure ``TicketOverwritePlan`` into a discord.py overwrites mapping."""
    result: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {}
    for entry in plan.entries:
        kwargs: dict[str, bool] = {}
        for perm in entry.allow:
            kwargs[perm] = True
        for perm in entry.deny:
            kwargs[perm] = False
        overwrite = discord.PermissionOverwrite(**kwargs)

        target: discord.Role | discord.Member | discord.Object | None
        if entry.target_kind == "everyone":
            target = guild.default_role
        elif entry.target_kind == "bot":
            target = guild.me
        elif entry.target_kind == "role":
            target = guild.get_role(entry.target_id)
        else:  # member
            target = guild.get_member(entry.target_id)
            if target is None:
                target = discord.Object(id=entry.target_id, type=discord.Member)

        if target is not None:
            result[target] = overwrite
    return result


def build_welcome_embed(
    *,
    ticket_name: str,
    type_label: str,
    opener_user_id: int | None,
    welcome_message: str,
    opener_left: bool = False,
) -> discord.Embed:
    """Build the welcome embed posted at the top of a newly opened ticket channel."""
    opener_text = f"<@{opener_user_id}>" if opener_user_id is not None else "Unknown"
    embed = discord.Embed(
        title=f"{type_label} — #{ticket_name}",
        description=welcome_message,
        color=discord.Color.orange() if opener_left else discord.Color.blurple(),
    )
    embed.add_field(name="Opened by", value=opener_text, inline=True)
    if opener_left:
        embed.add_field(
            name="Status",
            value="Opener left the server. Ticket stays open until a manager closes it.",
            inline=False,
        )
    embed.set_footer(text="Use the Close button below or /ticket close when finished.")
    return embed


def embed_from_summary_spec(spec: TranscriptSummarySpec) -> discord.Embed:
    """Convert a pure ``TranscriptSummarySpec`` into a ``discord.Embed``."""
    embed = discord.Embed(
        title=spec.title,
        description=spec.description,
        color=discord.Color.green(),
    )
    for name, value, inline in spec.fields:
        embed.add_field(name=name, value=value, inline=inline)
    if spec.footer:
        embed.set_footer(text=spec.footer)
    return embed


def _extract_transcript_message(msg: Any) -> TranscriptMessage:
    author = getattr(msg, "author", None)
    author_name = (
        getattr(author, "display_name", None) or getattr(author, "name", None) or "Unknown"
    )
    author_id = int(getattr(author, "id", 0) or 0)
    attachments = tuple(
        TranscriptAttachment(
            filename=str(getattr(att, "filename", "file")),
            size=int(getattr(att, "size", 0) or 0),
        )
        for att in (getattr(msg, "attachments", None) or ())
    )
    embed_titles = tuple(
        str(getattr(emb, "title", ""))
        for emb in (getattr(msg, "embeds", None) or ())
        if getattr(emb, "title", None)
    )
    created_at = getattr(msg, "created_at", None) or datetime.now(UTC)
    return TranscriptMessage(
        created_at=created_at,
        author_name=str(author_name),
        author_id=author_id,
        content=str(getattr(msg, "content", "") or ""),
        attachments=attachments,
        embed_titles=embed_titles,
    )


class TicketService:
    """Coordinates ticket open/close workflows, transcripts, activity tracking, and recovery."""

    def __init__(
        self,
        bot: EconomyBot,
        *,
        activity_throttle_seconds: float = ACTIVITY_THROTTLE_SECONDS,
        channel_create_timeout_seconds: float = CHANNEL_CREATE_TIMEOUT_SECONDS,
    ) -> None:
        self.bot = bot
        self._activity_throttle = activity_throttle_seconds
        self._channel_create_timeout = channel_create_timeout_seconds
        self._open_channel_ids: set[int] = set()
        self._known_ticket_channel_ids: set[int] = set()
        self._last_activity_write: dict[int, float] = {}
        self._pending_activity: dict[int, datetime] = {}
        self._member_locks: dict[uuid.UUID, asyncio.Lock] = {}
        # Maps ticket_id -> (removed_role_ids, added_role_ids) for failed manage-role reconciles.
        self._pending_role_reconciles: dict[uuid.UUID, tuple[set[int], set[int]]] = {}

    def _get_member_lock(self, ticket_id: uuid.UUID) -> asyncio.Lock:
        lock = self._member_locks.get(ticket_id)
        if lock is None:
            lock = asyncio.Lock()
            self._member_locks[ticket_id] = lock
        return lock

    def is_open_ticket_channel(self, channel_id: int) -> bool:
        return channel_id in self._open_channel_ids

    def is_ticket_channel(self, channel_id: int) -> bool:
        """Return True if ``channel_id`` is an open or known ticket channel."""
        return channel_id in self._open_channel_ids or channel_id in self._known_ticket_channel_ids

    async def hydrate_open_channels(self) -> None:
        """Load open/closing and all known ticket channel IDs into memory at startup."""
        async with self.bot.database.sessions() as session:
            self._open_channel_ids = await tickets_db.list_open_ticket_channel_ids(session)
            self._known_ticket_channel_ids = await tickets_db.list_all_ticket_channel_ids(session)
            self._known_ticket_channel_ids |= self._open_channel_ids

    async def record_activity(
        self,
        channel_id: int,
        *,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Record non-bot message activity, throttled to <= 1 DB write per ticket per minute.

        Throttled timestamps are buffered (keeping the latest) so they are flushed before
        inactivity decisions rather than dropped.
        """
        if channel_id not in self._open_channel_ids:
            return False

        mono = time.monotonic() if now_mono is None else now_mono
        when = now_utc or datetime.now(UTC)
        last = self._last_activity_write.get(channel_id)
        if last is not None and (mono - last) < self._activity_throttle:
            existing = self._pending_activity.get(channel_id)
            if existing is None or when > existing:
                self._pending_activity[channel_id] = when
            return False

        pending = self._pending_activity.pop(channel_id, None)
        latest = max(pending, when) if pending is not None else when

        self._last_activity_write[channel_id] = mono
        async with self.bot.database.sessions.begin() as session:
            updated = await tickets_db.touch_ticket_activity(session, channel_id, now_utc=latest)
        if not updated:
            self._open_channel_ids.discard(channel_id)
            self._last_activity_write.pop(channel_id, None)
            self._pending_activity.pop(channel_id, None)
        return updated

    async def flush_pending_activity(self, channel_id: int | None = None) -> int:
        """Flush buffered latest activity timestamps to the database."""
        if channel_id is not None:
            pending = self._pending_activity.pop(channel_id, None)
            if pending is None:
                return 0
            items = [(channel_id, pending)]
        else:
            if not self._pending_activity:
                return 0
            items = list(self._pending_activity.items())
            self._pending_activity.clear()

        flushed = 0
        now_mono = time.monotonic()
        for cid, when in items:
            try:
                async with self.bot.database.sessions.begin() as session:
                    updated = await tickets_db.touch_ticket_activity(session, cid, now_utc=when)
                if updated:
                    self._last_activity_write[cid] = now_mono
                    flushed += 1
                else:
                    self._open_channel_ids.discard(cid)
                    self._last_activity_write.pop(cid, None)
            except Exception:
                # Re-queue so a transient DB error does not lose the latest timestamp.
                existing = self._pending_activity.get(cid)
                if existing is None or when > existing:
                    self._pending_activity[cid] = when
                LOGGER.warning("Failed to flush pending ticket activity for channel %s", cid)
        return flushed

    async def _delete_channel_best_effort(self, channel: Any, reason: str) -> None:
        delete_fn = getattr(channel, "delete", None)
        if delete_fn is None:
            return
        with contextlib.suppress(discord.HTTPException, TimeoutError):
            await delete_fn(reason=reason)

    # --- Open workflow (spec section 8.1) ------------------------------------

    async def open_ticket(
        self,
        guild: discord.Guild,
        member: discord.Member,
        type_id: uuid.UUID,
        *,
        close_view_factory: Callable[[uuid.UUID], discord.ui.View] | None = None,
    ) -> TicketOpenResult:
        """Validate permissions and open a new private ticket channel."""
        role_ids = [r.id for r in getattr(member, "roles", ())]
        is_owner = guild.owner_id is not None and member.id == guild.owner_id
        bot_user_id = (
            guild.me.id if guild.me is not None else (self.bot.user.id if self.bot.user else 0)
        )

        # Fast pre-check outside the row lock to reject invalid requests without contention.
        async with self.bot.database.sessions() as session:
            ticket_type = await tickets_db.get_ticket_type(session, type_id)
            settings = await tickets_db.get_ticket_settings(session, guild.id)
            if ticket_type is None or ticket_type.guild_id != guild.id:
                return TicketOpenResult(ok=False, message="That ticket type no longer exists.")
            if not ticket_type.enabled:
                return TicketOpenResult(
                    ok=False, message=f"Ticket type **{ticket_type.label}** is currently disabled."
                )
            if not ticket_type.manage_role_ids:
                return TicketOpenResult(
                    ok=False,
                    message=(
                        f"Ticket type **{ticket_type.label}** has no manage roles configured yet."
                    ),
                )
            if not can_open_ticket(role_ids, ticket_type.open_role_ids, is_guild_owner=is_owner):
                return TicketOpenResult(
                    ok=False,
                    message=(
                        f"You do not have a role that can open **{ticket_type.label}** tickets."
                    ),
                )
            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )
            if rules.max_open_per_user > 0:
                current_open = await tickets_db.count_open_tickets_for_user(
                    session, guild.id, ticket_type.id, member.id
                )
                if current_open >= rules.max_open_per_user:
                    return TicketOpenResult(
                        ok=False,
                        message=(
                            f"You already have {current_open} open **{ticket_type.label}** "
                            f"ticket(s) (limit: {rules.max_open_per_user})."
                        ),
                    )

        created_channel: discord.TextChannel | None = None
        ticket_id: uuid.UUID | None = None
        channel_name = ""
        locked_type: TicketType = ticket_type
        locked_rules: ResolvedTicketRules = rules

        try:
            async with self.bot.database.sessions.begin() as session:
                # Re-fetch and revalidate type config & roles under the row lock.
                reloaded_type = await tickets_db.get_ticket_type(session, type_id, lock=True)
                reloaded_settings = await tickets_db.get_ticket_settings(session, guild.id)
                if reloaded_type is None or reloaded_type.guild_id != guild.id:
                    raise _OpenPreconditionError("That ticket type no longer exists.")
                if not reloaded_type.enabled:
                    raise _OpenPreconditionError(
                        f"Ticket type **{reloaded_type.label}** is currently disabled."
                    )
                if not reloaded_type.manage_role_ids:
                    raise _OpenPreconditionError(
                        f"Ticket type **{reloaded_type.label}** has no manage roles configured yet."
                    )
                if not can_open_ticket(
                    role_ids, reloaded_type.open_role_ids, is_guild_owner=is_owner
                ):
                    raise _OpenPreconditionError(
                        f"You do not have a role that can open **{reloaded_type.label}** tickets."
                    )

                locked_type = reloaded_type
                locked_rules = resolve_rules(
                    tickets_db.rule_layer_from_settings(reloaded_settings),
                    tickets_db.rule_layer_from_type(locked_type),
                )

                category: discord.CategoryChannel | None = None
                if locked_type.parent_category_id is not None:
                    raw_cat = guild.get_channel(locked_type.parent_category_id)
                    if isinstance(raw_cat, discord.CategoryChannel):
                        category = raw_cat
                    else:
                        raise _OpenPreconditionError(
                            "The configured category for this ticket type no longer exists. "
                            "Ask an admin to update it with `/tickets type category`."
                        )

                missing_perms = bot_category_perm_errors(guild, category)
                if missing_perms:
                    raise _OpenPreconditionError(
                        "I am missing required permissions in the ticket category: "
                        f"**{', '.join(missing_perms)}**."
                    )

                if category is not None:
                    cat_channels = getattr(category, "channels", None)
                    if (
                        isinstance(cat_channels, (list, tuple, set))
                        and len(cat_channels) >= CATEGORY_MAX_CHANNELS
                    ):
                        raise _OpenPreconditionError(
                            f"The ticket category **{category.name}** is full "
                            f"(Discord's {CATEGORY_MAX_CHANNELS}-channel limit). "
                            "Ask an admin to free up space or assign a new category with "
                            "`/tickets type category`."
                        )

                if locked_rules.max_open_per_user > 0:
                    current_open = await tickets_db.count_open_tickets_for_user(
                        session, guild.id, locked_type.id, member.id
                    )
                    if current_open >= locked_rules.max_open_per_user:
                        raise _MaxOpenExceededError

                plan = build_ticket_overwrite_plan(
                    guild_id=guild.id,
                    bot_user_id=bot_user_id,
                    opener_user_id=member.id,
                    manage_role_ids=locked_type.manage_role_ids,
                )
                overwrites = build_discord_overwrites(guild, plan)

                number = await tickets_db.allocate_ticket_number(session, locked_type.id)
                channel_name = format_ticket_channel_name(locked_type.key, number)

                create_task = asyncio.create_task(
                    guild.create_text_channel(
                        name=channel_name,
                        category=category,
                        overwrites=overwrites,
                        reason=f"Ticket #{channel_name} opened by {member} ({member.id})",
                    )
                )
                try:
                    created_channel = await asyncio.wait_for(
                        asyncio.shield(create_task),
                        timeout=self._channel_create_timeout,
                    )
                except TimeoutError:

                    def _cleanup_late_channel(fut: asyncio.Task[discord.TextChannel]) -> None:
                        if fut.cancelled():
                            return
                        try:
                            late_ch = fut.result()
                        except Exception:
                            return
                        if late_ch is not None:
                            asyncio.create_task(
                                self._delete_channel_best_effort(
                                    late_ch, "Cleanup timed-out ticket channel creation"
                                )
                            )

                    create_task.add_done_callback(_cleanup_late_channel)
                    raise

                ticket = await tickets_db.insert_ticket(
                    session,
                    guild_id=guild.id,
                    type_id=locked_type.id,
                    number=number,
                    channel_id=created_channel.id,
                    opener_user_id=member.id,
                )
                ticket_id = ticket.id
                await logging_db.record_bot_audit_event(
                    session,
                    guild.id,
                    event_type="ticket_opened",
                    actor_user_id=member.id,
                    subject_user_id=member.id,
                    details={
                        "ticket_id": str(ticket.id),
                        "ticket_name": channel_name,
                        "type_key": locked_type.key,
                        "channel_id": created_channel.id,
                    },
                )
        except _OpenPreconditionError as exc:
            return TicketOpenResult(ok=False, message=exc.message)
        except _MaxOpenExceededError:
            return TicketOpenResult(
                ok=False,
                message=(
                    f"You already have the maximum number of open **{locked_type.label}** "
                    f"tickets ({locked_rules.max_open_per_user})."
                ),
            )
        except TimeoutError:
            LOGGER.warning(
                "Timed out creating ticket channel in guild %s after %.1fs",
                guild.id,
                self._channel_create_timeout,
            )
            return TicketOpenResult(
                ok=False,
                message="Timed out while creating the ticket channel. Please try again.",
            )
        except discord.HTTPException as exc:
            if getattr(exc, "code", None) == 30013:
                return TicketOpenResult(
                    ok=False,
                    message=(
                        f"The ticket category is full (Discord's {CATEGORY_MAX_CHANNELS}-channel "
                        "limit). Ask an admin to free up space or assign a new category with "
                        "`/tickets type category`."
                    ),
                )
            LOGGER.warning(
                "Failed to create ticket channel in guild %s: %s", guild.id, type(exc).__name__
            )
            return TicketOpenResult(
                ok=False,
                message=f"Could not create the ticket channel ({type(exc).__name__}).",
            )
        except Exception:
            if created_channel is not None:
                with contextlib.suppress(discord.HTTPException):
                    await created_channel.delete(reason="Rollback failed ticket DB insert")
            raise

        assert created_channel is not None and ticket_id is not None
        self._open_channel_ids.add(created_channel.id)
        self._known_ticket_channel_ids.add(created_channel.id)

        # Post welcome embed with Close button and manage-role pings (T7).
        ping_text = " ".join(f"<@&{rid}>" for rid in locked_type.manage_role_ids)
        allowed = discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=rid) for rid in locked_type.manage_role_ids],
        )
        welcome_embed = build_welcome_embed(
            ticket_name=channel_name,
            type_label=locked_type.label,
            opener_user_id=member.id,
            welcome_message=locked_rules.welcome_message,
        )
        view = close_view_factory(ticket_id) if close_view_factory is not None else None
        try:
            send_kwargs: dict[str, Any] = {
                "content": ping_text or None,
                "embed": welcome_embed,
                "allowed_mentions": allowed,
            }
            if view is not None:
                send_kwargs["view"] = view
            welcome_msg = await created_channel.send(**send_kwargs)
            async with self.bot.database.sessions.begin() as session:
                await tickets_db.set_ticket_welcome_message_id(session, ticket_id, welcome_msg.id)
        except discord.HTTPException as exc:
            LOGGER.warning(
                "Opened ticket %s but failed to post welcome message: %s",
                ticket_id,
                type(exc).__name__,
            )

        return TicketOpenResult(
            ok=True,
            message=f"Opened ticket {created_channel.mention}.",
            ticket_id=ticket_id,
            channel=created_channel,
        )

    # --- Close workflow (spec section 8.3) -----------------------------------

    async def close_ticket(
        self,
        guild: discord.Guild,
        ticket_id: uuid.UUID,
        *,
        actor_user_id: int | None,
        actor_role_ids: Collection[int],
        is_guild_owner: bool = False,
        reason: str | None = None,
        auto_close: bool = False,
        bypass_auth: bool = False,
        last_activity_cutoff: datetime | None = None,
    ) -> TicketCloseResult:
        """Authorize, atomically transition ``open -> closing``, post transcript, and delete."""
        clean_reason = (reason or "").strip()[:CLOSE_REASON_MAX_LENGTH] or None

        async with self.bot.database.sessions() as session:
            ticket = await tickets_db.get_ticket(session, ticket_id)
            if ticket is None or ticket.guild_id != guild.id:
                return TicketCloseResult(ok=False, message="Ticket not found.")
            if ticket.status != TicketStatus.OPEN.value:
                return TicketCloseResult(
                    ok=False, message="This ticket is already being closed or is already closed."
                )
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            settings = await tickets_db.get_ticket_settings(session, guild.id)
            if ticket_type is None:
                return TicketCloseResult(ok=False, message="Ticket type not found.")

            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )

        if not bypass_auth:
            if actor_user_id is None or not can_close_ticket(
                actor_user_id,
                actor_role_ids,
                opener_user_id=ticket.opener_user_id,
                manage_role_ids=ticket_type.manage_role_ids,
                opener_can_close=rules.opener_can_close,
                is_guild_owner=is_guild_owner,
            ):
                return TicketCloseResult(
                    ok=False, message="You do not have permission to close this ticket."
                )
            if rules.require_close_reason and not clean_reason:
                return TicketCloseResult(
                    ok=False, message="A close reason is required for this ticket type."
                )

        async with self.bot.database.sessions.begin() as session:
            closing_ticket = await tickets_db.transition_open_to_closing(
                session,
                ticket_id,
                closed_by_user_id=actor_user_id,
                close_reason=clean_reason,
                last_activity_cutoff=last_activity_cutoff,
            )

        if closing_ticket is None:
            return TicketCloseResult(ok=False, message="This ticket is already being closed.")

        claimed_until = getattr(closing_ticket, "close_claimed_until", None)
        if not isinstance(claimed_until, datetime):
            claimed_until = None
        return await self._finish_closing_ticket(
            guild,
            closing_ticket,
            ticket_type,
            rules,
            auto_close=auto_close,
            claimed_until=claimed_until,
        )

    async def _resolve_text_channel(
        self, guild: discord.Guild, channel_id: int
    ) -> tuple[discord.abc.Messageable | None, bool]:
        """Return ``(channel, definitely_deleted)``.

        Only a confirmed 404 (``discord.NotFound``) sets ``definitely_deleted=True``.
        Forbidden, HTTP 5xx, and timeouts leave ``definitely_deleted=False``.
        """
        ch = guild.get_channel(channel_id)
        if ch is not None:
            return (ch if isinstance(ch, discord.abc.Messageable) else None), False
        try:
            fetched = await guild.fetch_channel(channel_id)
            return (fetched if isinstance(fetched, discord.abc.Messageable) else None), False
        except discord.NotFound:
            return None, True
        except (discord.HTTPException, TimeoutError):
            return None, False

    async def _lock_ticket_channel_readonly(
        self,
        guild: discord.Guild,
        channel: Any,
        ticket: Ticket,
    ) -> list[tuple[discord.Member | discord.Object, discord.PermissionOverwrite | None]]:
        """Set opener and added members to ``send_messages=False`` before collecting history."""
        set_perms = getattr(channel, "set_permissions", None)
        if not callable(set_perms):
            return []

        member_ids: list[int] = []
        if ticket.opener_user_id is not None:
            member_ids.append(ticket.opener_user_id)
        for uid in getattr(ticket, "added_user_ids", None) or ():
            if uid not in member_ids:
                member_ids.append(uid)

        overwrites_map = getattr(channel, "overwrites", None)
        overwrites_for = getattr(channel, "overwrites_for", None)
        saved: list[tuple[discord.Member | discord.Object, discord.PermissionOverwrite | None]] = []

        for uid in member_ids:
            target: discord.Member | discord.Object | None = guild.get_member(uid)
            if target is None:
                target = discord.Object(id=uid, type=discord.Member)

            prev: discord.PermissionOverwrite | None = None
            if isinstance(overwrites_map, dict) and target in overwrites_map:
                existing = overwrites_map[target]
                if isinstance(existing, discord.PermissionOverwrite):
                    prev = discord.PermissionOverwrite.from_pair(*existing.pair())
            elif callable(overwrites_for):
                candidate = overwrites_for(target)
                if isinstance(candidate, discord.PermissionOverwrite) and not candidate.is_empty():
                    prev = discord.PermissionOverwrite.from_pair(*candidate.pair())

            if prev is not None:
                readonly = discord.PermissionOverwrite.from_pair(*prev.pair())
                readonly.send_messages = False
            else:
                readonly = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=False,
                    read_message_history=True,
                    attach_files=True,
                )

            try:
                await set_perms(
                    target,
                    overwrite=readonly,
                    reason="Ticket closing: locking channel read-only for transcript",
                )
                saved.append((target, prev))
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Could not set read-only overwrite for user %s in ticket %s: %s",
                    uid,
                    ticket.id,
                    type(exc).__name__,
                )
        return saved

    async def _restore_ticket_channel_overwrites(
        self,
        channel: Any,
        saved: list[tuple[discord.Member | discord.Object, discord.PermissionOverwrite | None]],
    ) -> None:
        """Best-effort restore member overwrites when a ticket close fails and reopens."""
        set_perms = getattr(channel, "set_permissions", None)
        if not callable(set_perms):
            return
        for target, prev in saved:
            with contextlib.suppress(discord.HTTPException, TimeoutError):
                await set_perms(
                    target,
                    overwrite=prev,
                    reason="Ticket close failed: restoring write permissions",
                )

    def _is_message_content_unavailable(self) -> bool:
        settings_obj = getattr(self.bot, "settings", None)
        return getattr(settings_obj, "enable_message_content_intent", True) is False

    async def _send_transcript_parts(
        self,
        destination: Any,
        *,
        ticket_name: str,
        parts: list[str],
        summary_embed: discord.Embed,
    ) -> str | None:
        """Send 1+ transcript ``.txt`` parts across as many messages as needed (<=10 files each).

        Returns the first message's ``jump_url``.
        """
        total_parts = len(parts)
        first_url: str | None = None

        for batch_start in range(0, total_parts, TRANSCRIPT_MAX_FILES_PER_MESSAGE):
            batch_parts = parts[batch_start : batch_start + TRANSCRIPT_MAX_FILES_PER_MESSAGE]
            files: list[discord.File] = []
            for offset, text in enumerate(batch_parts):
                part_num = batch_start + offset + 1
                filename = (
                    f"{ticket_name}-transcript.txt"
                    if total_parts == 1
                    else f"{ticket_name}-transcript-part{part_num}.txt"
                )
                files.append(discord.File(io.BytesIO(text.encode("utf-8")), filename=filename))

            send_kwargs: dict[str, Any] = {
                "allowed_mentions": discord.AllowedMentions.none(),
            }
            if batch_start == 0:
                send_kwargs["embed"] = summary_embed
            else:
                batch_end = batch_start + len(batch_parts)
                send_kwargs["content"] = (
                    f"Transcript continuation for **#{ticket_name}** "
                    f"(parts {batch_start + 1}–{batch_end} of {total_parts})."
                )

            if len(files) == 1:
                send_kwargs["file"] = files[0]
            else:
                send_kwargs["files"] = files

            posted = await destination.send(**send_kwargs)
            if batch_start == 0:
                first_url = getattr(posted, "jump_url", None)

        return first_url

    async def _release_claim_safely(
        self, ticket_id: uuid.UUID, claimed_until: datetime | None
    ) -> None:
        if claimed_until is None:
            return
        with contextlib.suppress(Exception):
            async with self.bot.database.sessions.begin() as session:
                await tickets_db.release_closing_ticket_claim(
                    session, ticket_id, claimed_until=claimed_until
                )

    async def _finish_closing_ticket(
        self,
        guild: discord.Guild,
        ticket: Ticket,
        ticket_type: TicketType,
        rules: ResolvedTicketRules,
        *,
        auto_close: bool,
        claimed_until: datetime | None = None,
    ) -> TicketCloseResult:
        """Complete a ``closing`` ticket: lock, transcript, persist URL, audit, delete, close."""
        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        channel, definitely_deleted = await self._resolve_text_channel(guild, ticket.channel_id)
        closed_at = datetime.now(UTC)

        if definitely_deleted:
            reason = ticket.close_reason or "channel deleted manually"
            existing_url = getattr(ticket, "transcript_message_url", None)
            async with self.bot.database.sessions.begin() as session:
                await tickets_db.mark_ticket_closed(
                    session,
                    ticket.id,
                    closed_at=closed_at,
                    close_reason=reason,
                    transcript_message_url=existing_url,
                )
                if not existing_url:
                    await logging_db.record_bot_audit_event(
                        session,
                        guild.id,
                        event_type="ticket_auto_closed" if auto_close else "ticket_closed",
                        actor_user_id=ticket.closed_by_user_id,
                        subject_user_id=ticket.opener_user_id,
                        details={
                            "ticket_id": str(ticket.id),
                            "ticket_name": ticket_name,
                            "reason": reason,
                            "no_transcript": True,
                        },
                    )
            self._open_channel_ids.discard(ticket.channel_id)
            self._last_activity_write.pop(ticket.channel_id, None)
            self._pending_activity.pop(ticket.channel_id, None)
            self._pending_role_reconciles.pop(ticket.id, None)
            self._member_locks.pop(ticket.id, None)
            return TicketCloseResult(
                ok=True,
                message=f"Ticket #{ticket_name} marked closed.",
                transcript_url=existing_url,
            )

        if channel is None:
            # Transient lookup error (5xx, Forbidden, timeout): keep retryable, never closed.
            await self._release_claim_safely(ticket.id, claimed_until)
            return TicketCloseResult(
                ok=False,
                message=(
                    "Could not reach the ticket channel right now. Close will retry automatically."
                ),
            )

        transcript_url: str | None = getattr(ticket, "transcript_message_url", None)
        transcript_parts: list[str] | None = None
        summary_embed: discord.Embed | None = None
        saved_overwrites: list[
            tuple[discord.Member | discord.Object, discord.PermissionOverwrite | None]
        ] = []
        audit_needed = transcript_url is None

        if rules.transcripts_enabled and not transcript_url:
            if rules.transcript_channel_id is None:
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=(
                        "Transcripts are enabled, but no transcript channel is configured. "
                        "Ticket was kept open."
                    ),
                )

            transcript_channel, _ = await self._resolve_text_channel(
                guild, rules.transcript_channel_id
            )
            is_ticket_ch = (
                rules.transcript_channel_id == ticket.channel_id
                or self.is_ticket_channel(rules.transcript_channel_id)
            )
            validation_error = validate_transcript_channel(
                guild, transcript_channel, is_ticket_channel=is_ticket_ch
            )
            if validation_error is not None:
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=f"{validation_error} Ticket was kept open so nothing is lost.",
                )

            # Lock channel read-only before reading history so no messages arrive mid-close.
            saved_overwrites = await self._lock_ticket_channel_readonly(guild, channel, ticket)

            try:
                raw_messages: list[TranscriptMessage] = []
                async for msg in channel.history(limit=None, oldest_first=True):
                    raw_messages.append(_extract_transcript_message(msg))
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to read history for ticket %s: %s", ticket.id, type(exc).__name__
                )
                await self._restore_ticket_channel_overwrites(channel, saved_overwrites)
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=(
                        f"Could not read channel history ({type(exc).__name__}). "
                        "Ticket was kept open."
                    ),
                )

            opener_label = (
                f"<@{ticket.opener_user_id}> ({ticket.opener_user_id})"
                if ticket.opener_user_id is not None
                else "Unknown"
            )
            if auto_close:
                closer_label = "System (inactivity)"
            elif ticket.closed_by_user_id is not None:
                closer_label = f"<@{ticket.closed_by_user_id}> ({ticket.closed_by_user_id})"
            else:
                closer_label = "System"

            content_unavailable = self._is_message_content_unavailable()
            part_limit = compute_transcript_part_limit(getattr(guild, "filesize_limit", None))
            transcript_parts = render_transcript_parts(
                ticket_name=ticket_name,
                type_label=ticket_type.label,
                guild_name=guild.name,
                opener_label=opener_label,
                closer_label=closer_label,
                opened_at=ticket.opened_at,
                closed_at=closed_at,
                reason=ticket.close_reason,
                messages=raw_messages,
                max_bytes=part_limit,
                message_content_unavailable=content_unavailable,
            )
            summary_spec = build_transcript_summary_spec(
                ticket_name=ticket_name,
                type_label=ticket_type.label,
                number=ticket.number,
                opener_user_id=ticket.opener_user_id,
                closer_user_id=ticket.closed_by_user_id,
                opened_at=ticket.opened_at,
                closed_at=closed_at,
                reason=ticket.close_reason,
                message_count=len(raw_messages),
                auto_closed=auto_close,
                part_count=len(transcript_parts),
                message_content_unavailable=content_unavailable,
            )
            summary_embed = embed_from_summary_spec(summary_spec)

            # Re-verify our close lease right before posting the transcript.
            if claimed_until is not None:
                async with self.bot.database.sessions.begin() as session:
                    renewed = await tickets_db.renew_closing_ticket_claim(
                        session, ticket.id, claimed_until
                    )
                if renewed is None:
                    await self._restore_ticket_channel_overwrites(channel, saved_overwrites)
                    return TicketCloseResult(
                        ok=False, message="Another worker took over closing this ticket."
                    )
                claimed_until = renewed

            try:
                transcript_url = await self._send_transcript_parts(
                    transcript_channel,
                    ticket_name=ticket_name,
                    parts=transcript_parts,
                    summary_embed=summary_embed,
                )
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to post transcript for ticket %s to channel %s: %s",
                    ticket.id,
                    rules.transcript_channel_id,
                    type(exc).__name__,
                )
                await self._restore_ticket_channel_overwrites(channel, saved_overwrites)
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=(
                        f"Failed to post transcript ({type(exc).__name__}). "
                        "Ticket was kept open so nothing is lost."
                    ),
                )

            # Persist transcript_message_url immediately before delete so retries never re-upload.
            if transcript_url:
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.set_ticket_transcript_url(
                        session,
                        ticket.id,
                        transcript_url,
                        claimed_until=claimed_until,
                    )
                ticket.transcript_message_url = transcript_url

            # Best-effort DM to opener if enabled (never blocks the close).
            if (
                rules.dm_transcript_to_opener
                and ticket.opener_user_id is not None
                and transcript_parts is not None
                and summary_embed is not None
            ):
                try:
                    user = self.bot.get_user(ticket.opener_user_id)
                    if user is None:
                        user = await self.bot.fetch_user(ticket.opener_user_id)
                    await self._send_transcript_parts(
                        user,
                        ticket_name=ticket_name,
                        parts=transcript_parts,
                        summary_embed=summary_embed,
                    )
                except (discord.HTTPException, TimeoutError):
                    LOGGER.debug(
                        "Could not DM transcript for ticket %s to user %s",
                        ticket.id,
                        ticket.opener_user_id,
                    )

        # Write audit event before deleting the channel (spec 8.3), once per ticket close.
        if audit_needed:
            audit_details: dict[str, Any] = {
                "ticket_id": str(ticket.id),
                "ticket_name": ticket_name,
                "type_key": ticket_type.key,
            }
            if ticket.close_reason:
                audit_details["reason"] = ticket.close_reason
            if transcript_url:
                audit_details["transcript_url"] = transcript_url
            elif not rules.transcripts_enabled:
                audit_details["no_transcript"] = True

            async with self.bot.database.sessions.begin() as session:
                await logging_db.record_bot_audit_event(
                    session,
                    guild.id,
                    event_type="ticket_auto_closed" if auto_close else "ticket_closed",
                    actor_user_id=ticket.closed_by_user_id,
                    subject_user_id=ticket.opener_user_id,
                    details=audit_details,
                )

        # Re-verify lease right before deleting the channel.
        if claimed_until is not None:
            async with self.bot.database.sessions.begin() as session:
                renewed = await tickets_db.renew_closing_ticket_claim(
                    session, ticket.id, claimed_until
                )
            if renewed is None:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            claimed_until = renewed

        # Delete the channel; ONLY confirmed 404 (or successful delete) allows marking closed.
        try:
            delete_fn = getattr(channel, "delete", None)
            if delete_fn is not None:
                await delete_fn(reason=f"Ticket #{ticket_name} closed")
        except discord.NotFound:
            pass
        except (discord.HTTPException, TimeoutError) as exc:
            LOGGER.warning(
                "Transcript posted for ticket %s but channel deletion failed: %s",
                ticket.id,
                type(exc).__name__,
            )
            await self._release_claim_safely(ticket.id, claimed_until)
            return TicketCloseResult(
                ok=False,
                message=(
                    f"Channel deletion failed ({type(exc).__name__}). "
                    "The transcript is saved and deletion will retry automatically."
                ),
                transcript_url=transcript_url,
            )

        async with self.bot.database.sessions.begin() as session:
            await tickets_db.mark_ticket_closed(
                session,
                ticket.id,
                closed_at=closed_at,
                transcript_message_url=transcript_url,
            )

        self._open_channel_ids.discard(ticket.channel_id)
        self._last_activity_write.pop(ticket.channel_id, None)
        self._pending_activity.pop(ticket.channel_id, None)
        self._pending_role_reconciles.pop(ticket.id, None)
        self._member_locks.pop(ticket.id, None)
        return TicketCloseResult(
            ok=True,
            message=f"Ticket #{ticket_name} closed.",
            transcript_url=transcript_url,
        )

    # --- Manage-role overwrite reconciliation & setup transcript sync --------

    async def _apply_role_reconcile_to_channel(
        self,
        guild: discord.Guild,
        channel: Any,
        *,
        removed_role_ids: Collection[int],
        added_role_ids: Collection[int],
    ) -> bool:
        set_perms = getattr(channel, "set_permissions", None)
        if not callable(set_perms):
            return False

        manager_overwrite = discord.PermissionOverwrite(
            **{perm: True for perm in MANAGER_ALLOW_PERMS}
        )
        ok = True
        for rid in removed_role_ids:
            target: discord.Role | discord.Object = guild.get_role(rid) or discord.Object(
                id=rid, type=discord.Role
            )
            try:
                await set_perms(
                    target,
                    overwrite=None,
                    reason="Ticket type manage role removed",
                )
            except discord.NotFound:
                continue
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning("Failed to remove role %s overwrite on %s: %s", rid, channel.id, exc)
                ok = False

        for rid in added_role_ids:
            role = guild.get_role(rid)
            if role is None:
                continue
            try:
                await set_perms(
                    role,
                    overwrite=manager_overwrite,
                    reason="Ticket type manage role added",
                )
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning("Failed to add role %s overwrite on %s: %s", rid, channel.id, exc)
                ok = False
        return ok

    def _queue_role_reconcile(
        self,
        ticket_id: uuid.UUID,
        removed_role_ids: Collection[int],
        added_role_ids: Collection[int],
    ) -> None:
        rem, add = self._pending_role_reconciles.get(ticket_id, (set(), set()))
        rem_set = (rem | set(removed_role_ids)) - set(added_role_ids)
        add_set = (add | set(added_role_ids)) - set(removed_role_ids)
        if rem_set or add_set:
            self._pending_role_reconciles[ticket_id] = (rem_set, add_set)
        else:
            self._pending_role_reconciles.pop(ticket_id, None)

    async def reconcile_type_manage_roles(
        self,
        guild: discord.Guild,
        type_id: uuid.UUID,
        *,
        removed_role_ids: Collection[int] = (),
        added_role_ids: Collection[int] = (),
    ) -> tuple[int, int]:
        """Reconcile Discord channel overwrites on all open tickets of ``type_id``.

        Returns ``(updated_count, failed_count)``. Failed tickets are queued for retry
        on the next recovery tick.
        """
        removed = set(removed_role_ids)
        added = set(added_role_ids)
        if not removed and not added:
            return 0, 0

        async with self.bot.database.sessions() as session:
            open_tickets = await tickets_db.list_open_tickets_for_type(session, type_id)

        updated = 0
        failed = 0
        for ticket in open_tickets:
            channel, definitely_deleted = await self._resolve_text_channel(guild, ticket.channel_id)
            if definitely_deleted:
                continue
            if channel is None:
                failed += 1
                self._queue_role_reconcile(ticket.id, removed, added)
                continue
            ok = await self._apply_role_reconcile_to_channel(
                guild, channel, removed_role_ids=removed, added_role_ids=added
            )
            if ok:
                updated += 1
            else:
                failed += 1
                self._queue_role_reconcile(ticket.id, removed, added)
        return updated, failed

    async def sync_setup_transcript_channel_role(
        self,
        guild: discord.Guild,
        role: discord.Role,
        *,
        granted: bool,
    ) -> bool:
        """Keep the setup-created transcript channel synced with ``manage_tickets`` grants."""
        async with self.bot.database.sessions() as session:
            settings = await tickets_db.get_ticket_settings(session, guild.id)
        setup_channel_id = (
            getattr(settings, "setup_transcript_channel_id", None) if settings is not None else None
        )
        if setup_channel_id is None:
            return False

        channel, _ = await self._resolve_text_channel(guild, setup_channel_id)
        if channel is None:
            return False
        set_perms = getattr(channel, "set_permissions", None)
        if not callable(set_perms):
            return False

        try:
            if granted:
                await set_perms(
                    role,
                    view_channel=True,
                    read_message_history=True,
                    reason="manage_tickets capability granted",
                )
            else:
                await set_perms(
                    role,
                    overwrite=None,
                    reason="manage_tickets capability revoked",
                )
            return True
        except (discord.HTTPException, TimeoutError) as exc:
            LOGGER.warning(
                "Failed to sync setup transcript channel %s for role %s (granted=%s): %s",
                setup_channel_id,
                role.id,
                granted,
                type(exc).__name__,
            )
            return False

    # --- Add / remove member (Q2) --------------------------------------------

    async def add_member(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        actor: discord.Member,
        target: discord.Member,
    ) -> TicketMemberResult:
        if target.bot:
            return TicketMemberResult(ok=False, message="Bots cannot be added to tickets.")

        async with self.bot.database.sessions() as session:
            ticket = await tickets_db.get_ticket_by_channel(session, channel.id)
            if ticket is None or ticket.status != TicketStatus.OPEN.value:
                return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            if ticket_type is None:
                return TicketMemberResult(ok=False, message="Ticket type not found.")

        role_ids = [r.id for r in getattr(actor, "roles", ())]
        is_owner = guild.owner_id is not None and actor.id == guild.owner_id
        if not can_manage_ticket(role_ids, ticket_type.manage_role_ids, is_guild_owner=is_owner):
            return TicketMemberResult(
                ok=False, message="Only managers of this ticket type can add members."
            )

        if target.id == ticket.opener_user_id:
            return TicketMemberResult(
                ok=False, message=f"{target.mention} is already the opener of this ticket."
            )

        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        async with self._get_member_lock(ticket.id):
            # Update DB first under row lock (enforces open status, dedup, and 10-member cap).
            try:
                async with self.bot.database.sessions.begin() as session:
                    row, changed = await tickets_db.add_ticket_member(session, ticket.id, target.id)
            except TicketMemberLimitError as exc:
                return TicketMemberResult(ok=False, message=str(exc))

            if row is None:
                return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
            if not changed:
                return TicketMemberResult(
                    ok=True, message=f"{target.mention} already had access to this ticket."
                )

            try:
                await channel.set_permissions(
                    target,
                    **{perm: True for perm in OPENER_ALLOW_PERMS},
                    reason=f"Added to ticket by {actor} ({actor.id})",
                )
            except (discord.HTTPException, TimeoutError) as exc:
                # Revert DB row so DB and Discord stay consistent.
                with contextlib.suppress(Exception):
                    async with self.bot.database.sessions.begin() as session:
                        await tickets_db.remove_ticket_member(session, ticket.id, target.id)
                return TicketMemberResult(
                    ok=False,
                    message=f"Failed to update channel permissions ({type(exc).__name__}).",
                )

            async with self.bot.database.sessions.begin() as session:
                await logging_db.record_bot_audit_event(
                    session,
                    guild.id,
                    event_type="ticket_member_added",
                    actor_user_id=actor.id,
                    subject_user_id=target.id,
                    details={
                        "ticket_id": str(ticket.id),
                        "ticket_name": ticket_name,
                        "channel_id": channel.id,
                    },
                )

        return TicketMemberResult(ok=True, message=f"Added {target.mention} to this ticket.")

    async def remove_member(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        actor: discord.Member,
        target: discord.Member,
    ) -> TicketMemberResult:
        async with self.bot.database.sessions() as session:
            ticket = await tickets_db.get_ticket_by_channel(session, channel.id)
            if ticket is None or ticket.status != TicketStatus.OPEN.value:
                return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            if ticket_type is None:
                return TicketMemberResult(ok=False, message="Ticket type not found.")

        role_ids = [r.id for r in getattr(actor, "roles", ())]
        is_owner = guild.owner_id is not None and actor.id == guild.owner_id
        if not can_manage_ticket(role_ids, ticket_type.manage_role_ids, is_guild_owner=is_owner):
            return TicketMemberResult(
                ok=False, message="Only managers of this ticket type can remove members."
            )

        if target.id == ticket.opener_user_id:
            return TicketMemberResult(
                ok=False, message="You cannot remove the ticket opener. Close the ticket instead."
            )

        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        async with self._get_member_lock(ticket.id):
            async with self.bot.database.sessions.begin() as session:
                row, changed = await tickets_db.remove_ticket_member(session, ticket.id, target.id)

            if row is None:
                return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
            if not changed:
                return TicketMemberResult(
                    ok=True, message=f"{target.mention} was not on the added-members list."
                )

            try:
                await channel.set_permissions(
                    target,
                    overwrite=None,
                    reason=f"Removed from ticket by {actor} ({actor.id})",
                )
            except (discord.HTTPException, TimeoutError) as exc:
                # Revert DB row so DB and Discord stay consistent.
                with contextlib.suppress(Exception):
                    async with self.bot.database.sessions.begin() as session:
                        await tickets_db.add_ticket_member(session, ticket.id, target.id)
                return TicketMemberResult(
                    ok=False,
                    message=f"Failed to update channel permissions ({type(exc).__name__}).",
                )

            async with self.bot.database.sessions.begin() as session:
                await logging_db.record_bot_audit_event(
                    session,
                    guild.id,
                    event_type="ticket_member_removed",
                    actor_user_id=actor.id,
                    subject_user_id=target.id,
                    details={
                        "ticket_id": str(ticket.id),
                        "ticket_name": ticket_name,
                        "channel_id": channel.id,
                    },
                )

        return TicketMemberResult(ok=True, message=f"Removed {target.mention} from this ticket.")

    # --- Listeners & recovery loop (Q7, section 8.4) -------------------------

    async def handle_channel_deleted(self, channel_id: int) -> bool:
        """Mark an ``open`` ticket closed immediately if its Discord channel was deleted manually.

        Never overwrites a ticket in ``closing`` state or with a ``transcript_message_url``,
        so the bot's own channel deletion during close preserves transcript URL and metadata.
        """
        self._open_channel_ids.discard(channel_id)
        self._last_activity_write.pop(channel_id, None)
        self._pending_activity.pop(channel_id, None)

        async with self.bot.database.sessions.begin() as session:
            ticket = await tickets_db.get_ticket_by_channel(session, channel_id)
            if (
                ticket is None
                or ticket.status != TicketStatus.OPEN.value
                or getattr(ticket, "transcript_message_url", None) is not None
            ):
                return False
            closed_row = await tickets_db.mark_ticket_closed(
                session,
                ticket.id,
                close_reason="channel deleted manually",
                only_if_open=True,
            )
            if closed_row is None:
                return False
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            ticket_name = (
                format_ticket_channel_name(ticket_type.key, ticket.number)
                if ticket_type is not None
                else f"ticket-{ticket.number:04d}"
            )
            await logging_db.record_bot_audit_event(
                session,
                ticket.guild_id,
                event_type="ticket_closed",
                actor_user_id=None,
                subject_user_id=ticket.opener_user_id,
                details={
                    "ticket_id": str(ticket.id),
                    "ticket_name": ticket_name,
                    "reason": "channel deleted manually",
                    "no_transcript": True,
                },
            )
        return True

    async def handle_opener_left(self, guild_id: int, user_id: int) -> int:
        """Keep open tickets open and update their welcome embed when the opener leaves (Q7)."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return 0

        async with self.bot.database.sessions() as session:
            tickets = await tickets_db.list_open_tickets_by_opener(session, guild_id, user_id)
            if not tickets:
                return 0
            settings = await tickets_db.get_ticket_settings(session, guild_id)
            type_map: dict[uuid.UUID, TicketType] = {}
            for t in tickets:
                if t.type_id not in type_map:
                    tt = await tickets_db.get_ticket_type(session, t.type_id)
                    if tt is not None:
                        type_map[t.type_id] = tt

        updated = 0
        for ticket in tickets:
            ticket_type = type_map.get(ticket.type_id)
            if ticket_type is None or ticket.welcome_message_id is None:
                continue
            channel, _ = await self._resolve_text_channel(guild, ticket.channel_id)
            if channel is None:
                continue
            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )
            ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
            new_embed = build_welcome_embed(
                ticket_name=ticket_name,
                type_label=ticket_type.label,
                opener_user_id=ticket.opener_user_id,
                welcome_message=rules.welcome_message,
                opener_left=True,
            )
            try:
                fetch_msg = getattr(channel, "fetch_message", None)
                if fetch_msg is not None:
                    welcome_msg = await fetch_msg(ticket.welcome_message_id)
                    await welcome_msg.edit(embed=new_embed)
                    updated += 1
            except discord.HTTPException:
                continue
        return updated

    async def run_recovery_tick(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        """Run one recovery pass: flush activity, resume closing, sync roles, check inactivity."""
        now = now_utc or datetime.now(UTC)
        stats = {"resumed": 0, "deleted": 0, "warned": 0, "auto_closed": 0}

        # Flush buffered activity timestamps before evaluating inactivity.
        await self.flush_pending_activity()

        async with self.bot.database.sessions() as session:
            active = await tickets_db.list_active_tickets_with_types(session)

        self._open_channel_ids = {t.channel_id for t, _tt, _s in active}
        self._known_ticket_channel_ids |= self._open_channel_ids

        for ticket, ticket_type, ticket_settings in active:
            guild = self.bot.get_guild(ticket.guild_id)
            if guild is None:
                continue

            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(ticket_settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )

            if ticket.status == TicketStatus.CLOSING.value:
                existing_claim = getattr(ticket, "close_claimed_until", None)
                if isinstance(existing_claim, datetime):
                    claim_utc = (
                        existing_claim.replace(tzinfo=UTC)
                        if existing_claim.tzinfo is None
                        else existing_claim.astimezone(UTC)
                    )
                    if claim_utc > now:
                        continue

                async with self.bot.database.sessions.begin() as session:
                    claimed = await tickets_db.claim_closing_ticket(session, ticket.id)
                if claimed is None:
                    continue
                claimed_dt = claimed if isinstance(claimed, datetime) else None

                res = await self._finish_closing_ticket(
                    guild,
                    ticket,
                    ticket_type,
                    rules,
                    auto_close=False,
                    claimed_until=claimed_dt,
                )
                if res.ok:
                    stats["resumed"] += 1
                continue

            # Open ticket: verify channel still exists.
            channel, definitely_deleted = await self._resolve_text_channel(guild, ticket.channel_id)
            if definitely_deleted:
                if await self.handle_channel_deleted(ticket.channel_id):
                    stats["deleted"] += 1
                continue
            if channel is None:
                continue

            # Retry any pending manage-role overwrite reconciliations.
            pending_roles = self._pending_role_reconciles.get(ticket.id)
            if pending_roles is not None:
                rem_roles, add_roles = pending_roles
                if await self._apply_role_reconcile_to_channel(
                    guild, channel, removed_role_ids=rem_roles, added_role_ids=add_roles
                ):
                    self._pending_role_reconciles.pop(ticket.id, None)

            # Evaluate inactivity (75% warn, 100% auto-close) with conditional DB updates.
            action = evaluate_inactivity(
                ticket.last_activity_at,
                now,
                rules.inactivity_close_hours,
                already_warned=ticket.inactivity_warned_at is not None,
            )
            if action is InactivityAction.WARN and rules.inactivity_close_hours:
                warn_cutoff = now - timedelta(
                    hours=rules.inactivity_close_hours * INACTIVITY_WARN_FRACTION
                )
                async with self.bot.database.sessions.begin() as session:
                    marked = await tickets_db.mark_inactivity_warned(
                        session,
                        ticket.id,
                        now_utc=now,
                        last_activity_cutoff=warn_cutoff,
                    )
                if marked:
                    try:
                        await channel.send(
                            f"This ticket has been inactive and will auto-close after "
                            f"**{rules.inactivity_close_hours} hour(s)** of inactivity. "
                            "Send a message to keep it open.",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        stats["warned"] += 1
                    except discord.HTTPException:
                        LOGGER.warning("Failed to send inactivity warning in ticket %s", ticket.id)
            elif action is InactivityAction.CLOSE and rules.inactivity_close_hours:
                close_cutoff = now - timedelta(hours=rules.inactivity_close_hours)
                res = await self.close_ticket(
                    guild,
                    ticket.id,
                    actor_user_id=None,
                    actor_role_ids=(),
                    reason=f"Auto-closed after {rules.inactivity_close_hours}h of inactivity",
                    auto_close=True,
                    bypass_auth=True,
                    last_activity_cutoff=close_cutoff,
                )
                if res.ok:
                    stats["auto_closed"] += 1

        return stats
