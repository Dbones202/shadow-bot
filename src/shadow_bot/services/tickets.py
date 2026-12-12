"""Ticketing service: open/close workflows, transcripts, activity throttling, and recovery."""

from __future__ import annotations

import contextlib
import io
import logging
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord

from shadow_bot.db import logging as logging_db
from shadow_bot.db import tickets as tickets_db
from shadow_bot.db.models import Ticket, TicketType
from shadow_bot.domain.tickets import (
    ACTIVITY_THROTTLE_SECONDS,
    CLOSE_REASON_MAX_LENGTH,
    InactivityAction,
    ResolvedTicketRules,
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
    evaluate_inactivity,
    format_ticket_channel_name,
    render_transcript,
    resolve_rules,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)


class _MaxOpenExceededError(Exception):
    """Internal sentinel used to roll back a number allocation when max_open is hit."""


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
    ) -> None:
        self.bot = bot
        self._activity_throttle = activity_throttle_seconds
        self._open_channel_ids: set[int] = set()
        self._last_activity_write: dict[int, float] = {}

    def is_open_ticket_channel(self, channel_id: int) -> bool:
        return channel_id in self._open_channel_ids

    async def hydrate_open_channels(self) -> None:
        """Load all currently open/closing ticket channel IDs into memory at startup."""
        async with self.bot.database.sessions() as session:
            self._open_channel_ids = await tickets_db.list_open_ticket_channel_ids(session)

    async def record_activity(
        self,
        channel_id: int,
        *,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Record non-bot message activity, throttled to <= 1 DB write per ticket per minute."""
        if channel_id not in self._open_channel_ids:
            return False

        mono = time.monotonic() if now_mono is None else now_mono
        last = self._last_activity_write.get(channel_id)
        if last is not None and (mono - last) < self._activity_throttle:
            return False

        self._last_activity_write[channel_id] = mono
        async with self.bot.database.sessions.begin() as session:
            updated = await tickets_db.touch_ticket_activity(session, channel_id, now_utc=now_utc)
        if not updated:
            self._open_channel_ids.discard(channel_id)
            self._last_activity_write.pop(channel_id, None)
        return updated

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

            role_ids = [r.id for r in getattr(member, "roles", ())]
            is_owner = guild.owner_id is not None and member.id == guild.owner_id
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

        category: discord.CategoryChannel | None = None
        if ticket_type.parent_category_id is not None:
            raw_cat = guild.get_channel(ticket_type.parent_category_id)
            if isinstance(raw_cat, discord.CategoryChannel):
                category = raw_cat
            else:
                return TicketOpenResult(
                    ok=False,
                    message=(
                        "The configured category for this ticket type no longer exists. "
                        "Ask an admin to update it with `/tickets type category`."
                    ),
                )

        missing_perms = bot_category_perm_errors(guild, category)
        if missing_perms:
            return TicketOpenResult(
                ok=False,
                message=(
                    "I am missing required permissions in the ticket category: "
                    f"**{', '.join(missing_perms)}**."
                ),
            )

        bot_user_id = (
            guild.me.id if guild.me is not None else (self.bot.user.id if self.bot.user else 0)
        )
        plan = build_ticket_overwrite_plan(
            guild_id=guild.id,
            bot_user_id=bot_user_id,
            opener_user_id=member.id,
            manage_role_ids=ticket_type.manage_role_ids,
        )
        overwrites = build_discord_overwrites(guild, plan)

        created_channel: discord.TextChannel | None = None
        ticket_id: uuid.UUID | None = None
        channel_name = ""

        try:
            async with self.bot.database.sessions.begin() as session:
                number = await tickets_db.allocate_ticket_number(session, ticket_type.id)
                if rules.max_open_per_user > 0:
                    current_open = await tickets_db.count_open_tickets_for_user(
                        session, guild.id, ticket_type.id, member.id
                    )
                    if current_open >= rules.max_open_per_user:
                        raise _MaxOpenExceededError

                channel_name = format_ticket_channel_name(ticket_type.key, number)
                created_channel = await guild.create_text_channel(
                    name=channel_name,
                    category=category,
                    overwrites=overwrites,
                    reason=f"Ticket #{channel_name} opened by {member} ({member.id})",
                )
                ticket = await tickets_db.insert_ticket(
                    session,
                    guild_id=guild.id,
                    type_id=ticket_type.id,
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
                        "type_key": ticket_type.key,
                        "channel_id": created_channel.id,
                    },
                )
        except _MaxOpenExceededError:
            return TicketOpenResult(
                ok=False,
                message=(
                    f"You already have the maximum number of open **{ticket_type.label}** "
                    f"tickets ({rules.max_open_per_user})."
                ),
            )
        except discord.HTTPException as exc:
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

        # Post welcome embed with Close button and manage-role pings (T7).
        ping_text = " ".join(f"<@&{rid}>" for rid in ticket_type.manage_role_ids)
        allowed = discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=rid) for rid in ticket_type.manage_role_ids],
        )
        welcome_embed = build_welcome_embed(
            ticket_name=channel_name,
            type_label=ticket_type.label,
            opener_user_id=member.id,
            welcome_message=rules.welcome_message,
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
            )

        if closing_ticket is None:
            return TicketCloseResult(ok=False, message="This ticket is already being closed.")

        return await self._finish_closing_ticket(
            guild, closing_ticket, ticket_type, rules, auto_close=auto_close
        )

    async def _resolve_text_channel(
        self, guild: discord.Guild, channel_id: int
    ) -> tuple[discord.abc.Messageable | None, bool]:
        """Return ``(channel, definitely_deleted)``."""
        ch = guild.get_channel(channel_id)
        if ch is not None:
            return (ch if isinstance(ch, discord.abc.Messageable) else None), False
        try:
            fetched = await guild.fetch_channel(channel_id)
            return (fetched if isinstance(fetched, discord.abc.Messageable) else None), False
        except discord.NotFound:
            return None, True
        except discord.HTTPException:
            return None, False

    async def _finish_closing_ticket(
        self,
        guild: discord.Guild,
        ticket: Ticket,
        ticket_type: TicketType,
        rules: ResolvedTicketRules,
        *,
        auto_close: bool,
    ) -> TicketCloseResult:
        """Complete a ticket in ``closing`` state (transcript -> audit -> delete -> closed)."""
        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        channel, definitely_deleted = await self._resolve_text_channel(guild, ticket.channel_id)
        closed_at = datetime.now(UTC)

        if definitely_deleted or channel is None:
            reason = ticket.close_reason or "channel deleted manually"
            async with self.bot.database.sessions.begin() as session:
                await tickets_db.mark_ticket_closed(
                    session,
                    ticket.id,
                    closed_at=closed_at,
                    close_reason=reason,
                )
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
            return TicketCloseResult(ok=True, message=f"Ticket #{ticket_name} marked closed.")

        transcript_url: str | None = None
        transcript_text: str | None = None
        summary_embed: discord.Embed | None = None

        if rules.transcripts_enabled:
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
            if transcript_channel is None:
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=(
                        "Could not reach the configured transcript channel. "
                        "Ticket was kept open so nothing is lost."
                    ),
                )

            try:
                raw_messages: list[TranscriptMessage] = []
                async for msg in channel.history(limit=None, oldest_first=True):
                    raw_messages.append(_extract_transcript_message(msg))
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Failed to read history for ticket %s: %s", ticket.id, type(exc).__name__
                )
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

            transcript_text = render_transcript(
                ticket_name=ticket_name,
                type_label=ticket_type.label,
                guild_name=guild.name,
                opener_label=opener_label,
                closer_label=closer_label,
                opened_at=ticket.opened_at,
                closed_at=closed_at,
                reason=ticket.close_reason,
                messages=raw_messages,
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
            )
            summary_embed = embed_from_summary_spec(summary_spec)
            filename = f"{ticket_name}-transcript.txt"

            try:
                file_obj = discord.File(
                    io.BytesIO(transcript_text.encode("utf-8")),
                    filename=filename,
                )
                posted = await transcript_channel.send(
                    embed=summary_embed,
                    file=file_obj,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                transcript_url = getattr(posted, "jump_url", None)
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Failed to post transcript for ticket %s to channel %s: %s",
                    ticket.id,
                    rules.transcript_channel_id,
                    type(exc).__name__,
                )
                async with self.bot.database.sessions.begin() as session:
                    await tickets_db.revert_closing_to_open(session, ticket.id)
                return TicketCloseResult(
                    ok=False,
                    message=(
                        f"Failed to post transcript ({type(exc).__name__}). "
                        "Ticket was kept open so nothing is lost."
                    ),
                )

            # Best-effort DM to opener if enabled (never blocks the close).
            if (
                rules.dm_transcript_to_opener
                and ticket.opener_user_id is not None
                and transcript_text is not None
                and summary_embed is not None
            ):
                try:
                    user = self.bot.get_user(ticket.opener_user_id)
                    if user is None:
                        user = await self.bot.fetch_user(ticket.opener_user_id)
                    dm_file = discord.File(
                        io.BytesIO(transcript_text.encode("utf-8")),
                        filename=filename,
                    )
                    await user.send(
                        embed=summary_embed,
                        file=dm_file,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    LOGGER.debug(
                        "Could not DM transcript for ticket %s to user %s",
                        ticket.id,
                        ticket.opener_user_id,
                    )

        # Write audit event before deleting the channel (spec 8.3).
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

        # Only now delete the channel and mark the row closed (T5, section 8.3).
        try:
            delete_fn = getattr(channel, "delete", None)
            if delete_fn is not None:
                await delete_fn(reason=f"Ticket #{ticket_name} closed")
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            LOGGER.warning(
                "Transcript posted for ticket %s but channel deletion failed: %s",
                ticket.id,
                type(exc).__name__,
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
        return TicketCloseResult(
            ok=True,
            message=f"Ticket #{ticket_name} closed.",
            transcript_url=transcript_url,
        )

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

        try:
            await channel.set_permissions(
                target,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                reason=f"Added to ticket by {actor} ({actor.id})",
            )
        except discord.HTTPException as exc:
            return TicketMemberResult(
                ok=False, message=f"Failed to update channel permissions ({type(exc).__name__})."
            )

        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        async with self.bot.database.sessions.begin() as session:
            _row, changed = await tickets_db.add_ticket_member(session, ticket.id, target.id)
            if changed:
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

        if not changed:
            return TicketMemberResult(
                ok=True, message=f"{target.mention} already had access to this ticket."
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

        try:
            await channel.set_permissions(
                target,
                overwrite=None,
                reason=f"Removed from ticket by {actor} ({actor.id})",
            )
        except discord.HTTPException as exc:
            return TicketMemberResult(
                ok=False, message=f"Failed to update channel permissions ({type(exc).__name__})."
            )

        ticket_name = format_ticket_channel_name(ticket_type.key, ticket.number)
        async with self.bot.database.sessions.begin() as session:
            _row, changed = await tickets_db.remove_ticket_member(session, ticket.id, target.id)
            if changed:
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

        if not changed:
            return TicketMemberResult(
                ok=True, message=f"{target.mention} was not on the added-members list."
            )
        return TicketMemberResult(ok=True, message=f"Removed {target.mention} from this ticket.")

    # --- Listeners & recovery loop (Q7, section 8.4) -------------------------

    async def handle_channel_deleted(self, channel_id: int) -> bool:
        """Mark a ticket closed immediately if its Discord channel was deleted manually."""
        self._open_channel_ids.discard(channel_id)
        self._last_activity_write.pop(channel_id, None)

        async with self.bot.database.sessions.begin() as session:
            ticket = await tickets_db.get_ticket_by_channel(session, channel_id)
            if ticket is None or ticket.status == TicketStatus.CLOSED.value:
                return False
            ticket_type = await tickets_db.get_ticket_type(session, ticket.type_id)
            ticket_name = (
                format_ticket_channel_name(ticket_type.key, ticket.number)
                if ticket_type is not None
                else f"ticket-{ticket.number:04d}"
            )
            await tickets_db.mark_ticket_closed(
                session,
                ticket.id,
                close_reason="channel deleted manually",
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
        """Run one 5-minute recovery pass: resume closing, detect deleted channels, inactivity."""
        now = now_utc or datetime.now(UTC)
        stats = {"resumed": 0, "deleted": 0, "warned": 0, "auto_closed": 0}

        async with self.bot.database.sessions() as session:
            active = await tickets_db.list_active_tickets_with_types(session)

        self._open_channel_ids = {t.channel_id for t, _tt, _s in active}

        for ticket, ticket_type, ticket_settings in active:
            guild = self.bot.get_guild(ticket.guild_id)
            if guild is None:
                continue

            rules = resolve_rules(
                tickets_db.rule_layer_from_settings(ticket_settings),
                tickets_db.rule_layer_from_type(ticket_type),
            )

            if ticket.status == TicketStatus.CLOSING.value:
                res = await self._finish_closing_ticket(
                    guild, ticket, ticket_type, rules, auto_close=False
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

            # Evaluate inactivity (75% warn, 100% auto-close).
            action = evaluate_inactivity(
                ticket.last_activity_at,
                now,
                rules.inactivity_close_hours,
                already_warned=ticket.inactivity_warned_at is not None,
            )
            if action is InactivityAction.WARN:
                async with self.bot.database.sessions.begin() as session:
                    marked = await tickets_db.mark_inactivity_warned(
                        session, ticket.id, now_utc=now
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
            elif action is InactivityAction.CLOSE:
                res = await self.close_ticket(
                    guild,
                    ticket.id,
                    actor_user_id=None,
                    actor_role_ids=(),
                    reason=f"Auto-closed after {rules.inactivity_close_hours}h of inactivity",
                    auto_close=True,
                    bypass_auth=True,
                )
                if res.ok:
                    stats["auto_closed"] += 1

        return stats
