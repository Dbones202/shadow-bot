"""Ticketing service: open/close workflows, transcripts, activity throttling, and recovery."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord

from shadow_bot.db import logging as logging_db
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.models import Ticket, TicketType
from shadow_bot.domain.permissions import Capability
from shadow_bot.domain.tickets import (
    ACTIVITY_THROTTLE_SECONDS,
    CATEGORY_MAX_CHANNELS,
    CHANNEL_CREATE_TIMEOUT_SECONDS,
    CLOSE_REASON_MAX_LENGTH,
    INACTIVITY_WARN_FRACTION,
    TRANSCRIPT_MAX_FILES_PER_MESSAGE,
    InactivityAction,
    ResolvedTicketRules,
    TicketCloseKind,
    TicketMemberLimitError,
    TicketOverwritePlan,
    TicketStatus,
    TranscriptAttachment,
    TranscriptMessage,
    TranscriptSummarySpec,
    build_ticket_overwrite_plan,
    build_transcript_overwrite_plan,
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

HISTORY_FETCH_TIMEOUT_SECONDS = 15


class _LeaseLostError(Exception):
    """Raised when a close worker loses its claim mid-operation."""


LOGGER = logging.getLogger(__name__)

DISCORD_CALL_TIMEOUT_SECONDS = 15.0
MAX_RECONCILE_PASSES = 3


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


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """Outcome of one desired-state overwrite reconciliation pass."""

    ok: bool
    applied_version: int | None = None
    dirty_cleared: bool = False
    lease_lost: bool = False

    def __bool__(self) -> bool:
        return self.ok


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
        self._channel_reconcile_locks: dict[int, asyncio.Lock] = {}

    def _get_channel_reconcile_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_reconcile_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_reconcile_locks[channel_id] = lock
        return lock

    def _discard_channel_reconcile_lock(self, channel_id: int) -> None:
        lock = self._channel_reconcile_locks.get(channel_id)
        if lock is not None and not lock.locked():
            self._channel_reconcile_locks.pop(channel_id, None)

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

        close_kind = (
            TicketCloseKind.AUTO_INACTIVE.value if auto_close else TicketCloseKind.MANUAL.value
        )
        async with self.bot.database.sessions.begin() as session:
            closing_ticket = await tickets_db.transition_open_to_closing(
                session,
                ticket_id,
                closed_by_user_id=actor_user_id,
                close_reason=clean_reason,
                close_kind=close_kind,
                last_activity_cutoff=last_activity_cutoff,
                transcript_required=rules.transcripts_enabled,
            )

        if closing_ticket is None:
            return TicketCloseResult(ok=False, message="This ticket is already being closed.")

        return await self._finish_closing_ticket(
            guild,
            closing_ticket,
            ticket_type,
            rules,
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
            fetched = await asyncio.wait_for(
                guild.fetch_channel(channel_id), DISCORD_CALL_TIMEOUT_SECONDS
            )
            return (fetched if isinstance(fetched, discord.abc.Messageable) else None), False
        except discord.NotFound:
            return None, True
        except (discord.HTTPException, TimeoutError):
            return None, False

    async def _fetch_fresh_text_channel(
        self, guild: discord.Guild, channel_id: int
    ) -> tuple[discord.abc.Messageable | None, bool]:
        """Fetch a fresh channel snapshot directly from Discord (never from cache).

        Returns ``(channel, definitely_deleted)``.
        """
        fetch_fn = getattr(guild, "fetch_channel", None)
        if not callable(fetch_fn):
            fetch_fn = getattr(self.bot, "fetch_channel", None)
        if not callable(fetch_fn):
            return None, False
        try:
            fetched = await asyncio.wait_for(fetch_fn(channel_id), DISCORD_CALL_TIMEOUT_SECONDS)
            return (fetched if isinstance(fetched, discord.abc.Messageable) else None), False
        except discord.NotFound:
            return None, True
        except (discord.HTTPException, TimeoutError):
            return None, False

    @staticmethod
    def _overwrite_target_kind(guild: discord.Guild, target: Any) -> str:
        if isinstance(target, discord.Role):
            return "role"
        if isinstance(target, (discord.Member, discord.User)):
            return "member"
        if isinstance(target, discord.Object):
            return "role" if target.type is discord.Role else "member"
        default_role = getattr(guild, "default_role", None)
        if default_role is not None and target == default_role:
            return "role"
        tid = getattr(target, "id", None)
        if tid is not None:
            if guild.get_role(tid) is not None:
                return "role"
            if guild.get_member(tid) is not None:
                return "member"
        if hasattr(target, "roles") or hasattr(target, "bot"):
            return "member"
        return "role"

    @staticmethod
    async def _resolve_member_in_guild(
        guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, bool]:
        """Resolve ``user_id`` via ``get_member`` then ``fetch_member``.

        Returns ``(member, ok)``. If the member left the guild (``NotFound`` or
        ``fetch_member`` unavailable), returns ``(None, True)`` so callers skip
        them without passing ``discord.Object`` to ``set_permissions``.
        Transient HTTP errors return ``(None, False)``.
        """
        member = guild.get_member(user_id)
        if member is not None:
            return member, True
        fetch_member = getattr(guild, "fetch_member", None)
        if not callable(fetch_member):
            return None, True
        try:
            fetched = await asyncio.wait_for(fetch_member(user_id), DISCORD_CALL_TIMEOUT_SECONDS)
            return fetched, True
        except discord.NotFound:
            return None, True
        except (discord.HTTPException, TimeoutError) as exc:
            LOGGER.warning(
                "Could not fetch member %s in guild %s: %s",
                user_id,
                guild.id,
                type(exc).__name__,
            )
            return None, False

    async def _apply_overwrite_plan_to_channel(
        self,
        guild: discord.Guild,
        channel: Any,
        plan: TicketOverwritePlan,
        *,
        reason: str,
        before_write: Callable[[], Awaitable[bool]] | None = None,
    ) -> tuple[bool, bool]:
        """Apply the full diff of ``plan`` to ``channel`` via ``set_permissions``.

        Returns ``(all_ok, aborted)``. ``aborted`` is ``True`` when ``before_write``
        returns ``False`` (e.g., lost close lease), stopping before the next write.
        Adds missing overwrites, updates changed ones, and removes undesired
        role/member overwrites while keeping ``@everyone`` deny and the bot's
        overwrite. Never passes ``discord.Object`` to ``set_permissions``.
        """
        set_perms = getattr(channel, "set_permissions", None)
        if not callable(set_perms):
            return False, False

        bot_user_id = (
            guild.me.id if guild.me is not None else (self.bot.user.id if self.bot.user else 0)
        )
        all_ok = True
        desired: dict[tuple[str, int], tuple[Any, discord.PermissionOverwrite]] = {}

        for entry in plan.entries:
            kwargs: dict[str, bool] = {}
            for perm in entry.allow:
                kwargs[perm] = True
            for perm in entry.deny:
                kwargs[perm] = False
            overwrite = discord.PermissionOverwrite(**kwargs)

            target: Any = None
            kind = "role"
            if entry.target_kind == "everyone":
                target = guild.default_role
                kind = "role"
            elif entry.target_kind == "bot":
                target = guild.me
                kind = "member"
            elif entry.target_kind == "role":
                target = guild.get_role(entry.target_id)
                kind = "role"
            else:  # member
                target, resolved_ok = await self._resolve_member_in_guild(guild, entry.target_id)
                kind = "member"
                if not resolved_ok:
                    all_ok = False
                    continue

            if target is None or isinstance(target, discord.Object):
                continue
            desired[(kind, target.id)] = (target, overwrite)

        current_map: dict[tuple[str, int], tuple[Any, discord.PermissionOverwrite]] = {}
        raw_overwrites = getattr(channel, "overwrites", None)
        if isinstance(raw_overwrites, dict):
            for existing_target, existing_ow in raw_overwrites.items():
                tid = getattr(existing_target, "id", None)
                if tid is None:
                    continue
                kind = self._overwrite_target_kind(guild, existing_target)
                current_map[(kind, tid)] = (existing_target, existing_ow)

        # Add missing or update changed overwrites.
        for key, (target, desired_ow) in desired.items():
            existing = current_map.get(key)
            if (
                existing is not None
                and isinstance(existing[1], discord.PermissionOverwrite)
                and existing[1].pair() == desired_ow.pair()
            ):
                continue
            if before_write is not None and not await before_write():
                return False, True
            try:
                await asyncio.wait_for(
                    set_perms(target, overwrite=desired_ow, reason=reason),
                    DISCORD_CALL_TIMEOUT_SECONDS,
                )
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to set overwrite for %s %s on channel %s: %s",
                    key[0],
                    key[1],
                    getattr(channel, "id", "?"),
                    type(exc).__name__,
                )
                all_ok = False

        # Remove undesired role/member overwrites (never removing @everyone or bot).
        for (kind, tid), (existing_target, _existing_ow) in current_map.items():
            if (kind, tid) in desired:
                continue
            if kind == "role" and tid == guild.id:
                continue
            if kind == "member" and tid == bot_user_id:
                continue

            remove_target = existing_target
            if isinstance(remove_target, discord.Object):
                if kind == "role":
                    remove_target = guild.get_role(tid)
                else:
                    remove_target, resolved_ok = await self._resolve_member_in_guild(guild, tid)
                    if not resolved_ok:
                        all_ok = False
                        continue
            if remove_target is None or isinstance(remove_target, discord.Object):
                continue

            if before_write is not None and not await before_write():
                return False, True
            try:
                await asyncio.wait_for(
                    set_perms(remove_target, overwrite=None, reason=reason),
                    DISCORD_CALL_TIMEOUT_SECONDS,
                )
            except discord.NotFound:
                continue
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to remove overwrite for %s %s on channel %s: %s",
                    kind,
                    tid,
                    getattr(channel, "id", "?"),
                    type(exc).__name__,
                )
                all_ok = False

        return all_ok, False

    async def reconcile_ticket_overwrites(
        self,
        ticket_id: uuid.UUID,
        *,
        guild: discord.Guild | None = None,
        before_write: Callable[[], Awaitable[bool]] | None = None,
    ) -> ReconcileResult:
        """Desired-state overwrite reconciler for one ticket channel (Design B).

        Serializes per channel via an ``asyncio.Lock``, reloads fresh DB state and a
        fresh Discord channel snapshot (``fetch_channel``) inside the lock, applies
        the diff, and conditionally clears ``overwrites_dirty`` only when
        ``overwrites_version`` still matches. Retries up to ``MAX_RECONCILE_PASSES``
        if the version bumps concurrently.
        """
        async with self.bot.database.sessions() as session:
            initial_ticket = await tickets_db.get_ticket(session, ticket_id)
            if initial_ticket is None or initial_ticket.status == TicketStatus.CLOSED.value:
                return ReconcileResult(ok=True, applied_version=None, dirty_cleared=True)
            channel_id = initial_ticket.channel_id

        applied_version: int | None = None
        async with self._get_channel_reconcile_lock(channel_id):
            for _ in range(MAX_RECONCILE_PASSES):
                async with self.bot.database.sessions() as session:
                    ticket = await tickets_db.get_ticket(session, ticket_id)
                    if ticket is None or ticket.status == TicketStatus.CLOSED.value:
                        return ReconcileResult(
                            ok=True, applied_version=applied_version, dirty_cleared=True
                        )
                    ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
                    if ticket_type is None:
                        return ReconcileResult(ok=False, applied_version=applied_version)
                    expected_version = int(getattr(ticket, "overwrites_version", 0) or 0)
                    status = ticket.status
                    opener_user_id = ticket.opener_user_id
                    added_user_ids = list(getattr(ticket, "added_user_ids", None) or ())
                    manage_role_ids = list(getattr(ticket_type, "manage_role_ids", None) or ())
                    guild_id = ticket.guild_id
                    curr_channel_id = ticket.channel_id

                target_guild = guild or self.bot.get_guild(guild_id)
                if target_guild is None:
                    return ReconcileResult(ok=False, applied_version=applied_version)

                channel, definitely_deleted = await self._fetch_fresh_text_channel(
                    target_guild, curr_channel_id
                )
                if definitely_deleted or channel is None:
                    return ReconcileResult(ok=False, applied_version=applied_version)

                bot_user_id = (
                    target_guild.me.id
                    if target_guild.me is not None
                    else (self.bot.user.id if self.bot.user else 0)
                )
                plan = build_ticket_overwrite_plan(
                    guild_id=target_guild.id,
                    bot_user_id=bot_user_id,
                    opener_user_id=opener_user_id,
                    manage_role_ids=manage_role_ids,
                    added_user_ids=added_user_ids,
                    read_only=(status == TicketStatus.CLOSING.value),
                )
                reason = (
                    "Ticket closing: syncing read-only channel overwrites"
                    if status == TicketStatus.CLOSING.value
                    else "Reconciling ticket channel overwrites from database"
                )
                all_ok, aborted = await self._apply_overwrite_plan_to_channel(
                    target_guild,
                    channel,
                    plan,
                    reason=reason,
                    before_write=before_write,
                )
                if aborted:
                    return ReconcileResult(
                        ok=False, applied_version=applied_version, lease_lost=True
                    )
                if not all_ok:
                    return ReconcileResult(ok=False, applied_version=applied_version)

                applied_version = expected_version
                async with self.bot.database.sessions.begin() as session:
                    cleared = await tickets_db.clear_ticket_overwrites_dirty(
                        session, ticket_id, expected_version
                    )
                if cleared:
                    return ReconcileResult(
                        ok=True, applied_version=applied_version, dirty_cleared=True
                    )

        return ReconcileResult(ok=False, applied_version=applied_version, dirty_cleared=False)

    async def reconcile_type_tickets(
        self,
        guild: discord.Guild,
        type_id: uuid.UUID,
    ) -> tuple[int, int]:
        """Reconcile Discord overwrites on all open/closing tickets of ``type_id``."""
        async with self.bot.database.sessions() as session:
            active_tickets = await tickets_db.list_open_tickets_for_type(session, type_id)

        updated = 0
        failed = 0
        for ticket in active_tickets:
            if await self.reconcile_ticket_overwrites(ticket.id, guild=guild):
                updated += 1
            else:
                failed += 1
        return updated, failed

    async def reconcile_transcript_overwrites(self, guild: discord.Guild) -> bool:
        """Desired-state overwrite reconciler for the setup transcript channel (Design B)."""
        async with self.bot.database.sessions() as session:
            initial_settings = await tickets_db.get_ticket_settings(session, guild.id)
            if initial_settings is None:
                return True
            setup_channel_id = getattr(initial_settings, "setup_transcript_channel_id", None)
            if setup_channel_id is None:
                if getattr(initial_settings, "transcript_overwrites_dirty", False):
                    expected_version = int(
                        getattr(initial_settings, "transcript_overwrites_version", 0) or 0
                    )
                    await tickets_db.clear_transcript_overwrites_dirty(
                        session, guild.id, expected_version
                    )
                    await session.commit()
                return True

        async with self._get_channel_reconcile_lock(setup_channel_id):
            for _ in range(MAX_RECONCILE_PASSES):
                async with self.bot.database.sessions() as session:
                    settings = await tickets_db.get_ticket_settings(session, guild.id)
                    if settings is None:
                        return True
                    expected_version = int(
                        getattr(settings, "transcript_overwrites_version", 0) or 0
                    )
                    curr_setup_channel_id = getattr(settings, "setup_transcript_channel_id", None)
                    if curr_setup_channel_id is None:
                        if getattr(settings, "transcript_overwrites_dirty", False):
                            await tickets_db.clear_transcript_overwrites_dirty(
                                session, guild.id, expected_version
                            )
                            await session.commit()
                        return True
                    grants = await permissions_db.list_grants(
                        session, guild.id, capability=Capability.MANAGE_TICKETS
                    )
                    manage_tickets_role_ids = [g.role_id for g in grants]

                channel, definitely_deleted = await self._fetch_fresh_text_channel(
                    guild, curr_setup_channel_id
                )
                if definitely_deleted:
                    async with self.bot.database.sessions.begin() as session:
                        await tickets_db.clear_transcript_overwrites_dirty(
                            session, guild.id, expected_version
                        )
                    return True
                if channel is None:
                    return False

                bot_user_id = (
                    guild.me.id
                    if guild.me is not None
                    else (self.bot.user.id if self.bot.user else 0)
                )
                plan = build_transcript_overwrite_plan(
                    guild_id=guild.id,
                    bot_user_id=bot_user_id,
                    guild_owner_id=guild.owner_id,
                    manage_tickets_role_ids=manage_tickets_role_ids,
                )
                all_ok, _aborted = await self._apply_overwrite_plan_to_channel(
                    guild,
                    channel,
                    plan,
                    reason="Reconciling setup transcript channel overwrites from database",
                )
                if not all_ok:
                    return False

                async with self.bot.database.sessions.begin() as session:
                    cleared = await tickets_db.clear_transcript_overwrites_dirty(
                        session, guild.id, expected_version
                    )
                if cleared:
                    return True

        return False

    def _is_message_content_unavailable(self) -> bool:
        settings_obj = getattr(self.bot, "settings", None)
        return getattr(settings_obj, "enable_message_content_intent", True) is False

    @staticmethod
    def _build_transcript_batch_kwargs(
        *,
        ticket_name: str,
        batch_start: int,
        batch_parts: list[str],
        total_parts: int,
        summary_embed: discord.Embed,
    ) -> dict[str, Any]:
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
        return send_kwargs

    async def _send_transcript_parts(
        self,
        destination: Any,
        *,
        ticket_name: str,
        parts: list[str],
        summary_embed: discord.Embed,
        before_send: Callable[[], Awaitable[bool]] | None = None,
    ) -> tuple[str | None, bool]:
        """Send 1+ transcript ``.txt`` parts to a destination (used for opener DMs).

        Returns ``(first_url, lease_lost)``.
        """
        total_parts = len(parts)
        first_url: str | None = None

        for batch_start in range(0, total_parts, TRANSCRIPT_MAX_FILES_PER_MESSAGE):
            if before_send is not None and not await before_send():
                return first_url, True
            batch_parts = parts[batch_start : batch_start + TRANSCRIPT_MAX_FILES_PER_MESSAGE]
            send_kwargs = self._build_transcript_batch_kwargs(
                ticket_name=ticket_name,
                batch_start=batch_start,
                batch_parts=batch_parts,
                total_parts=total_parts,
                summary_embed=summary_embed,
            )
            posted = await asyncio.wait_for(
                destination.send(**send_kwargs), DISCORD_CALL_TIMEOUT_SECONDS
            )
            if batch_start == 0:
                first_url = getattr(posted, "jump_url", None)

        return first_url, False

    async def _delete_partial_transcript_messages(
        self,
        transcript_channel: Any,
        message_ids: Collection[int],
        *,
        ticket_id: uuid.UUID,
        claim_token: uuid.UUID,
        before_delete: Callable[[], Awaitable[bool]] | None = None,
    ) -> tuple[bool, bool]:
        """Delete leftover partial transcript messages before re-uploading.

        Removes each message ID from ``transcript_message_ids`` in the DB only
        after a successful delete or confirmed ``discord.NotFound``.
        Returns ``(all_deleted_or_not_found, lease_lost)``.
        """
        get_partial = getattr(transcript_channel, "get_partial_message", None)
        fetch_msg = getattr(transcript_channel, "fetch_message", None)
        all_ok = True
        for mid in message_ids:
            if before_delete is not None and not await before_delete():
                return False, True
            deleted_or_gone = False
            try:
                if callable(get_partial):
                    await asyncio.wait_for(get_partial(mid).delete(), DISCORD_CALL_TIMEOUT_SECONDS)
                    deleted_or_gone = True
                elif callable(fetch_msg):
                    msg = await asyncio.wait_for(fetch_msg(mid), DISCORD_CALL_TIMEOUT_SECONDS)
                    await asyncio.wait_for(msg.delete(), DISCORD_CALL_TIMEOUT_SECONDS)
                    deleted_or_gone = True
                else:
                    all_ok = False
                    continue
            except discord.NotFound:
                deleted_or_gone = True
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to delete partial transcript message %s for ticket %s: %s",
                    mid,
                    ticket_id,
                    type(exc).__name__,
                )
                all_ok = False

            if deleted_or_gone:
                async with self.bot.database.sessions.begin() as session:
                    removed = await tickets_db.remove_transcript_message_id(
                        session, ticket_id, claim_token, mid
                    )
                if not removed:
                    return False, True

        return all_ok, False

    async def _release_claim_safely(
        self, ticket_id: uuid.UUID, claim_token: uuid.UUID | None
    ) -> None:
        if claim_token is None:
            return
        with contextlib.suppress(Exception):
            async with self.bot.database.sessions.begin() as session:
                await tickets_db.release_closing_ticket_claim(session, ticket_id, claim_token)

    async def _finish_closing_ticket(
        self,
        guild: discord.Guild,
        ticket: Ticket,
        ticket_type: TicketType,
        rules: ResolvedTicketRules,
    ) -> TicketCloseResult:
        """Durable, fenced close state machine (Design A).

        Order: claim -> read-only overwrites (Design B) -> transcript (resume rules)
        -> idempotent audit -> delete channel -> fenced finalize to ``closed``.
        """
        claim_token = getattr(ticket, "close_claim_token", None)
        if not isinstance(claim_token, uuid.UUID):
            return TicketCloseResult(
                ok=False, message="Another worker took over closing this ticket."
            )

        # A transcript required when the close began (or a partial upload already
        # started) stays required even if staff disabled transcripts meanwhile, so
        # the source channel is never deleted without its transcript.
        if not rules.transcripts_enabled and (
            getattr(ticket, "transcript_required", None) is True
            or getattr(ticket, "transcript_message_ids", None)
        ):
            rules = replace(rules, transcripts_enabled=True)

        close_kind = getattr(ticket, "close_kind", None) or TicketCloseKind.MANUAL.value
        auto_close = close_kind == TicketCloseKind.AUTO_INACTIVE.value
        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        closed_at = datetime.now(UTC)
        closing_version = int(getattr(ticket, "overwrites_version", 0) or 0)

        async def _renew() -> Ticket | None:
            async with self.bot.database.sessions.begin() as session:
                return await tickets_db.renew_closing_ticket_claim(session, ticket.id, claim_token)

        async def _renew_ok() -> bool:
            return (await _renew()) is not None

        async def _rollback(message: str) -> TicketCloseResult:
            if await _renew() is None:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            async with self.bot.database.sessions.begin() as session:
                reverted = await tickets_db.revert_closing_to_open(session, ticket.id, claim_token)
            if reverted is not None:
                await self.reconcile_ticket_overwrites(ticket.id, guild=guild)
            return TicketCloseResult(ok=False, message=message)

        channel, definitely_deleted = await self._resolve_text_channel(guild, ticket.channel_id)

        if definitely_deleted:
            if await _renew() is None:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            reason = ticket.close_reason or "channel deleted manually"
            existing_url = getattr(ticket, "transcript_message_url", None)
            transcript_complete = bool(getattr(ticket, "transcript_complete", False))
            audit_details: dict[str, Any] = {
                "ticket_id": str(ticket.id),
                "ticket_name": ticket_name,
                "type_key": ticket_type.key,
                "reason": reason,
            }
            if existing_url:
                audit_details["transcript_url"] = existing_url
            elif not transcript_complete:
                audit_details["no_transcript"] = True

            async with self.bot.database.sessions.begin() as session:
                await tickets_db.record_close_audit_once(
                    session,
                    ticket.id,
                    claim_token,
                    guild_id=guild.id,
                    event_type="ticket_auto_closed" if auto_close else "ticket_closed",
                    actor_user_id=ticket.closed_by_user_id,
                    subject_user_id=ticket.opener_user_id,
                    details=audit_details,
                    audited_at=closed_at,
                )
                closed_row = await tickets_db.mark_ticket_closed(
                    session,
                    ticket.id,
                    claim_token=claim_token,
                    closed_at=closed_at,
                    close_reason=reason,
                    transcript_message_url=existing_url,
                )
            if closed_row is None:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            self._open_channel_ids.discard(ticket.channel_id)
            self._last_activity_write.pop(ticket.channel_id, None)
            self._pending_activity.pop(ticket.channel_id, None)
            return TicketCloseResult(
                ok=True,
                message=f"Ticket #{ticket_name} marked closed.",
                transcript_url=existing_url,
            )

        if channel is None:
            # Transient lookup error (5xx, Forbidden, timeout): release claim so recovery retries.
            await self._release_claim_safely(ticket.id, claim_token)
            return TicketCloseResult(
                ok=False,
                message=(
                    "Could not reach the ticket channel right now. Close will retry automatically."
                ),
            )

        transcript_complete = bool(getattr(ticket, "transcript_complete", False))
        transcript_url: str | None = getattr(ticket, "transcript_message_url", None)
        close_audited_at = getattr(ticket, "close_audited_at", None)
        transcript_channel: Any = None

        # Pre-validate transcript destination before locking channel read-only.
        if rules.transcripts_enabled and not transcript_complete:
            if rules.transcript_channel_id is None:
                return await _rollback(
                    "Transcripts are enabled, but no transcript channel is configured. "
                    "Ticket was kept open."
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
                return await _rollback(
                    f"{validation_error} Ticket was kept open so nothing is lost."
                )

        # Design B: close requires confirmed read-only state at >= closing_version
        # with no remaining dirty state before reading history.
        if not transcript_complete and close_audited_at is None:
            if await _renew() is None:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            reconcile_res = await self.reconcile_ticket_overwrites(
                ticket.id, guild=guild, before_write=_renew_ok
            )
            if reconcile_res.lease_lost:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            if (
                not reconcile_res.ok
                or not reconcile_res.dirty_cleared
                or reconcile_res.applied_version is None
                or reconcile_res.applied_version < closing_version
            ):
                return await _rollback(
                    "Could not lock the ticket channel read-only before closing. "
                    "Ticket was kept open so no messages are missed."
                )

        # Design A: durable transcript upload with partial-upload cleanup & per-batch fencing.
        if rules.transcripts_enabled and not transcript_complete:
            assert transcript_channel is not None
            leftover_ids = list(getattr(ticket, "transcript_message_ids", None) or ())
            if leftover_ids:
                cleanup_channel_id = (
                    getattr(ticket, "transcript_channel_id_used", None)
                    or rules.transcript_channel_id
                )
                if cleanup_channel_id == rules.transcript_channel_id:
                    cleanup_channel: Any = transcript_channel
                    cleanup_deleted = False
                elif cleanup_channel_id is not None:
                    cleanup_channel, cleanup_deleted = await self._resolve_text_channel(
                        guild, cleanup_channel_id
                    )
                else:
                    cleanup_channel, cleanup_deleted = None, False

                if cleanup_deleted:
                    if await _renew() is None:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                    async with self.bot.database.sessions.begin() as session:
                        cleared = await tickets_db.clear_transcript_message_ids(
                            session, ticket.id, claim_token
                        )
                    if not cleared:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                    ticket.transcript_message_ids = []
                    ticket.transcript_channel_id_used = None
                elif cleanup_channel is None:
                    await self._release_claim_safely(ticket.id, claim_token)
                    return TicketCloseResult(
                        ok=False,
                        message=(
                            "Could not reach the previous transcript channel to clean up "
                            "partial uploads. Close will retry automatically."
                        ),
                    )
                else:
                    cleaned_all, lease_lost = await self._delete_partial_transcript_messages(
                        cleanup_channel,
                        leftover_ids,
                        ticket_id=ticket.id,
                        claim_token=claim_token,
                        before_delete=_renew_ok,
                    )
                    if lease_lost:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                    if not cleaned_all:
                        await self._release_claim_safely(ticket.id, claim_token)
                        return TicketCloseResult(
                            ok=False,
                            message=(
                                "Could not delete all previous partial transcript messages. "
                                "Close will retry automatically."
                            ),
                        )
                    async with self.bot.database.sessions.begin() as session:
                        cleared = await tickets_db.clear_transcript_message_ids(
                            session, ticket.id, claim_token
                        )
                    if not cleared:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                    ticket.transcript_message_ids = []
                    ticket.transcript_channel_id_used = None

            async def _read_history() -> list[TranscriptMessage]:
                collected: list[TranscriptMessage] = []
                history = channel.history(limit=None, oldest_first=True).__aiter__()
                while True:
                    # Bound each page fetch so a stalled request can't outlive the
                    # lease or hold up the rest of the recovery pass.
                    try:
                        msg = await asyncio.wait_for(
                            history.__anext__(), timeout=HISTORY_FETCH_TIMEOUT_SECONDS
                        )
                    except StopAsyncIteration:
                        return collected
                    collected.append(_extract_transcript_message(msg))
                    if len(collected) % 100 == 0 and not await _renew_ok():
                        raise _LeaseLostError

            try:
                raw_messages = await _read_history()
            except _LeaseLostError:
                return TicketCloseResult(
                    ok=False, message="Another worker took over closing this ticket."
                )
            except (discord.HTTPException, TimeoutError) as exc:
                LOGGER.warning(
                    "Failed to read history for ticket %s: %s", ticket.id, type(exc).__name__
                )
                return await _rollback(
                    f"Could not read channel history ({type(exc).__name__}). Ticket was kept open."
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

            total_parts = len(transcript_parts)
            first_url: str | None = None
            batch_starts = list(range(0, total_parts, TRANSCRIPT_MAX_FILES_PER_MESSAGE))

            for batch_idx, batch_start in enumerate(batch_starts):
                # Renew lease before EVERY batch send.
                if await _renew() is None:
                    return TicketCloseResult(
                        ok=False, message="Another worker took over closing this ticket."
                    )

                batch_parts = transcript_parts[
                    batch_start : batch_start + TRANSCRIPT_MAX_FILES_PER_MESSAGE
                ]
                send_kwargs = self._build_transcript_batch_kwargs(
                    ticket_name=ticket_name,
                    batch_start=batch_start,
                    batch_parts=batch_parts,
                    total_parts=total_parts,
                    summary_embed=summary_embed,
                )
                try:
                    posted = await asyncio.wait_for(
                        transcript_channel.send(**send_kwargs), DISCORD_CALL_TIMEOUT_SECONDS
                    )
                except (discord.HTTPException, TimeoutError) as exc:
                    LOGGER.warning(
                        "Failed to post transcript batch %d for ticket %s to channel %s: %s",
                        batch_idx + 1,
                        ticket.id,
                        rules.transcript_channel_id,
                        type(exc).__name__,
                    )
                    if batch_idx == 0:
                        return await _rollback(
                            f"Failed to post transcript ({type(exc).__name__}). "
                            "Ticket was kept open so nothing is lost."
                        )
                    await self._release_claim_safely(ticket.id, claim_token)
                    return TicketCloseResult(
                        ok=False,
                        message=(
                            f"Failed to post transcript continuation ({type(exc).__name__}). "
                            "Close will retry automatically."
                        ),
                    )

                posted_id = getattr(posted, "id", None)
                used_channel_id = (
                    getattr(transcript_channel, "id", None) or rules.transcript_channel_id
                )
                if batch_idx == 0:
                    first_url = getattr(posted, "jump_url", None)

                is_last_batch = batch_idx == len(batch_starts) - 1
                if is_last_batch:
                    async with self.bot.database.sessions.begin() as session:
                        completed = await tickets_db.mark_transcript_complete(
                            session,
                            ticket.id,
                            claim_token,
                            first_url or "",
                            last_message_id=int(posted_id) if posted_id is not None else None,
                            channel_id=used_channel_id if batch_idx == 0 else None,
                        )
                    if not completed:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                    transcript_complete = True
                    transcript_url = first_url
                else:
                    if posted_id is not None:
                        async with self.bot.database.sessions.begin() as session:
                            appended = await tickets_db.append_transcript_message_id(
                                session,
                                ticket.id,
                                claim_token,
                                int(posted_id),
                                channel_id=used_channel_id if batch_idx == 0 else None,
                            )
                        if not appended:
                            return TicketCloseResult(
                                ok=False, message="Another worker took over closing this ticket."
                            )

            # Best-effort DM to opener if enabled (never blocks the close, but respects lease).
            if rules.dm_transcript_to_opener and ticket.opener_user_id is not None:
                try:
                    user = self.bot.get_user(ticket.opener_user_id)
                    if user is None:
                        if not await _renew_ok():
                            return TicketCloseResult(
                                ok=False, message="Another worker took over closing this ticket."
                            )
                        user = await asyncio.wait_for(
                            self.bot.fetch_user(ticket.opener_user_id),
                            DISCORD_CALL_TIMEOUT_SECONDS,
                        )
                    _, dm_lease_lost = await self._send_transcript_parts(
                        user,
                        ticket_name=ticket_name,
                        parts=transcript_parts,
                        summary_embed=summary_embed,
                        before_send=_renew_ok,
                    )
                    if dm_lease_lost:
                        return TicketCloseResult(
                            ok=False, message="Another worker took over closing this ticket."
                        )
                except (discord.HTTPException, TimeoutError):
                    LOGGER.debug(
                        "Could not DM transcript for ticket %s to user %s",
                        ticket.id,
                        ticket.opener_user_id,
                    )

        # Idempotent audit in ONE transaction (guarded by close_audited_at IS NULL + token).
        if await _renew() is None:
            return TicketCloseResult(
                ok=False, message="Another worker took over closing this ticket."
            )
        audit_details = {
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
            await tickets_db.record_close_audit_once(
                session,
                ticket.id,
                claim_token,
                guild_id=guild.id,
                event_type="ticket_auto_closed" if auto_close else "ticket_closed",
                actor_user_id=ticket.closed_by_user_id,
                subject_user_id=ticket.opener_user_id,
                details=audit_details,
                audited_at=closed_at,
            )

        # Renew lease right before deleting the channel.
        if await _renew() is None:
            return TicketCloseResult(
                ok=False, message="Another worker took over closing this ticket."
            )

        # Delete the channel; ONLY confirmed NotFound or successful delete allows marking closed.
        try:
            delete_fn = getattr(channel, "delete", None)
            if delete_fn is not None:
                await asyncio.wait_for(
                    delete_fn(reason=f"Ticket #{ticket_name} closed"),
                    DISCORD_CALL_TIMEOUT_SECONDS,
                )
        except discord.NotFound:
            pass
        except (discord.HTTPException, TimeoutError) as exc:
            LOGGER.warning(
                "Channel deletion failed for ticket %s: %s",
                ticket.id,
                type(exc).__name__,
            )
            await self._release_claim_safely(ticket.id, claim_token)
            return TicketCloseResult(
                ok=False,
                message=(
                    f"Channel deletion failed ({type(exc).__name__}). "
                    "Deletion will retry automatically."
                ),
                transcript_url=transcript_url,
            )

        # Fenced finalize to closed.
        async with self.bot.database.sessions.begin() as session:
            closed_row = await tickets_db.mark_ticket_closed(
                session,
                ticket.id,
                claim_token=claim_token,
                closed_at=closed_at,
                transcript_message_url=transcript_url,
            )
        if closed_row is None:
            return TicketCloseResult(
                ok=False, message="Another worker took over closing this ticket."
            )

        self._open_channel_ids.discard(ticket.channel_id)
        self._last_activity_write.pop(ticket.channel_id, None)
        self._pending_activity.pop(ticket.channel_id, None)
        self._discard_channel_reconcile_lock(ticket.channel_id)
        return TicketCloseResult(
            ok=True,
            message=f"Ticket #{ticket_name} closed.",
            transcript_url=transcript_url,
        )

    # --- Add / remove member (Q2, Design B) ----------------------------------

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
        # Update DB under SELECT ... FOR UPDATE (serializes with open -> closing),
        # marking overwrites_dirty=True and recording the audit in the same transaction.
        try:
            async with self.bot.database.sessions.begin() as session:
                row, changed = await tickets_db.add_ticket_member(session, ticket.id, target.id)
                if row is not None and changed:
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
        except TicketMemberLimitError as exc:
            return TicketMemberResult(ok=False, message=str(exc))

        if row is None:
            return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
        if not changed:
            return TicketMemberResult(
                ok=True, message=f"{target.mention} already had access to this ticket."
            )

        synced = await self.reconcile_ticket_overwrites(ticket.id, guild=guild)
        if not synced:
            return TicketMemberResult(
                ok=True,
                message=(
                    f"Added {target.mention} to this ticket. "
                    "Discord channel sync pending; will retry automatically."
                ),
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
        async with self.bot.database.sessions.begin() as session:
            row, changed = await tickets_db.remove_ticket_member(session, ticket.id, target.id)
            if row is not None and changed:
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

        if row is None:
            return TicketMemberResult(ok=False, message="This channel is not an open ticket.")
        if not changed:
            return TicketMemberResult(
                ok=True, message=f"{target.mention} was not on the added-members list."
            )

        synced = await self.reconcile_ticket_overwrites(ticket.id, guild=guild)
        if not synced:
            return TicketMemberResult(
                ok=True,
                message=(
                    f"Removed {target.mention} from this ticket. "
                    "Discord channel sync pending; will retry automatically."
                ),
            )
        return TicketMemberResult(ok=True, message=f"Removed {target.mention} from this ticket.")

    # --- Listeners & recovery loop (Q7, section 8.4) -------------------------

    async def handle_channel_deleted(self, channel_id: int) -> bool:
        """Mark an ``open`` ticket closed immediately if its Discord channel was deleted manually.

        Never overwrites a ticket in ``closing`` state or with a completed transcript,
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
                or getattr(ticket, "transcript_complete", False)
            ):
                return False
            closed_row = await tickets_db.mark_ticket_closed(
                session,
                ticket.id,
                close_reason="channel deleted manually",
                close_kind=TicketCloseKind.CHANNEL_MISSING.value,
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
        """Run one recovery pass: flush activity, sync dirty channels, resume closing, idle."""
        now = now_utc or datetime.now(UTC)
        stats = {
            "resumed": 0,
            "deleted": 0,
            "warned": 0,
            "auto_closed": 0,
            "reconciled": 0,
            "transcript_reconciled": 0,
        }

        # Flush buffered activity timestamps before evaluating inactivity.
        await self.flush_pending_activity()

        # Reconcile dirty setup transcript channels (Design B).
        try:
            async with self.bot.database.sessions() as session:
                dirty_settings = await tickets_db.list_dirty_transcript_settings(session)
        except Exception:
            LOGGER.exception("Failed to list dirty transcript settings during recovery")
            dirty_settings = []

        for setting in dirty_settings:
            guild = self.bot.get_guild(setting.guild_id)
            if guild is None:
                continue
            try:
                if await self.reconcile_transcript_overwrites(guild):
                    stats["transcript_reconciled"] += 1
            except Exception:
                LOGGER.exception(
                    "Failed to reconcile transcript channel overwrites for guild %s",
                    setting.guild_id,
                )

        async with self.bot.database.sessions() as session:
            active = await tickets_db.list_active_tickets_with_types(session)

        self._open_channel_ids = {t.channel_id for t, _tt, _s in active}
        self._known_ticket_channel_ids |= self._open_channel_ids

        # Reconcile EVERY dirty ticket (open or closing) first, on its own,
        # before close resume or inactivity processing (Design B / P1-2).
        for ticket, _ticket_type, _ticket_settings in active:
            if not getattr(ticket, "overwrites_dirty", False):
                continue
            guild = self.bot.get_guild(ticket.guild_id)
            if guild is None:
                continue
            try:
                if await self.reconcile_ticket_overwrites(ticket.id, guild=guild):
                    stats["reconciled"] += 1
            except Exception:
                LOGGER.exception("Failed to reconcile dirty overwrites for ticket %s", ticket.id)

        for ticket, ticket_type, ticket_settings in active:
            guild = self.bot.get_guild(ticket.guild_id)
            if guild is None:
                continue

            try:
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
                        claimed_ticket = await tickets_db.claim_closing_ticket(session, ticket.id)
                    if claimed_ticket is None:
                        continue

                    # Always use the fresh claimed row (never the pre-claim snapshot).
                    res = await self._finish_closing_ticket(
                        guild,
                        claimed_ticket,
                        ticket_type,
                        rules,
                    )
                    if res.ok:
                        stats["resumed"] += 1
                    continue

                # Open ticket: verify channel still exists.
                channel, definitely_deleted = await self._resolve_text_channel(
                    guild, ticket.channel_id
                )
                if definitely_deleted:
                    if await self.handle_channel_deleted(ticket.channel_id):
                        stats["deleted"] += 1
                    continue
                if channel is None:
                    continue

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
                            LOGGER.warning(
                                "Failed to send inactivity warning in ticket %s", ticket.id
                            )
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
            except Exception:
                LOGGER.exception("Recovery tick failed for ticket %s", ticket.id)

        return stats
