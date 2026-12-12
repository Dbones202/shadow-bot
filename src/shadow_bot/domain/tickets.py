"""Pure ticketing rules, validation, formatting, permission planning, and transcripts.

Zero Discord or SQLAlchemy imports so every policy decision (T1–T8, Q1–Q7),
rule-resolution precedence, channel overwrite plan, inactivity threshold, and
transcript formatter can be tested deterministically.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from shadow_bot.domain.durations import relative_timestamp
from shadow_bot.domain.logging import EMBED_DESCRIPTION_LIMIT, EMBED_FIELD_LIMIT, truncate_text

# Retention & operational constants.
TICKET_RETENTION_DAYS = 365
ACTIVITY_THROTTLE_SECONDS = 60.0
RECOVERY_INTERVAL_MINUTES = 5
INACTIVITY_WARN_FRACTION = 0.75
TRANSCRIPT_MAX_BYTES = 7_500_000  # Safely under Discord's 8 MiB standard upload limit.

# Field limits.
TYPE_KEY_MIN_LENGTH = 2
TYPE_KEY_MAX_LENGTH = 20
TYPE_LABEL_MAX_LENGTH = 80
TYPE_DESCRIPTION_MAX_LENGTH = 200
WELCOME_MESSAGE_MAX_LENGTH = 1000
CLOSE_REASON_MAX_LENGTH = 500
PANEL_MAX_BUTTONS = 5
PANEL_MAX_SELECT_OPTIONS = 25

# Built-in rule defaults (spec section 4).
DEFAULT_MAX_OPEN_PER_USER = 1
DEFAULT_OPENER_CAN_CLOSE = True
DEFAULT_REQUIRE_CLOSE_REASON = False
DEFAULT_INACTIVITY_CLOSE_HOURS: int | None = None
DEFAULT_TRANSCRIPTS_ENABLED = True
DEFAULT_TRANSCRIPT_CHANNEL_ID: int | None = None
DEFAULT_DM_TRANSCRIPT_TO_OPENER = False
DEFAULT_WELCOME_MESSAGE = (
    "Thanks for opening a ticket! Please describe how we can help, "
    "and a team member will be with you shortly."
)

DEFAULT_SETUP_CATEGORY_NAME = "Tickets"
DEFAULT_SETUP_TRANSCRIPT_CHANNEL_NAME = "ticket-transcripts"
DEFAULT_STARTER_TYPE_KEY = "help"
DEFAULT_STARTER_TYPE_LABEL = "Help"
DEFAULT_STARTER_TYPE_DESCRIPTION = "General help and support questions."

_KEY_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,18}[a-z0-9])$")
_CHANNEL_MENTION_RE = re.compile(r"^<#(\d+)>$")


class TicketStatus(StrEnum):
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"


class InactivityAction(StrEnum):
    NONE = "none"
    WARN = "warn"
    CLOSE = "close"


class TicketValidationError(ValueError):
    """Raised when a ticket type key, label, or rule value is invalid."""


RULE_NAMES: tuple[str, ...] = (
    "max_open_per_user",
    "opener_can_close",
    "require_close_reason",
    "inactivity_close_hours",
    "transcripts_enabled",
    "transcript_channel_id",
    "dm_transcript_to_opener",
    "welcome_message",
)


@dataclass(frozen=True, slots=True)
class TicketRuleLayer:
    """Partial set of ticket rules (used for server defaults or per-type overrides)."""

    max_open_per_user: int | None = None
    opener_can_close: bool | None = None
    require_close_reason: bool | None = None
    inactivity_close_hours: int | None = None
    transcripts_enabled: bool | None = None
    transcript_channel_id: int | None = None
    dm_transcript_to_opener: bool | None = None
    welcome_message: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedTicketRules:
    """Effective ticket rules after resolving type override -> server default -> built-in."""

    max_open_per_user: int
    opener_can_close: bool
    require_close_reason: bool
    inactivity_close_hours: int | None
    transcripts_enabled: bool
    transcript_channel_id: int | None
    dm_transcript_to_opener: bool
    welcome_message: str


@dataclass(frozen=True, slots=True)
class OverwriteEntry:
    """Plain-data representation of one Discord channel permission overwrite."""

    target_kind: str  # "everyone", "role", "member", "bot"
    target_id: int
    allow: frozenset[str]
    deny: frozenset[str]


@dataclass(frozen=True, slots=True)
class TicketOverwritePlan:
    """Full permission-overwrite plan for a private ticket channel (T3)."""

    entries: tuple[OverwriteEntry, ...]


@dataclass(frozen=True, slots=True)
class TranscriptAttachment:
    """Metadata-only representation of a Discord attachment (Q4)."""

    filename: str
    size: int


@dataclass(frozen=True, slots=True)
class TranscriptMessage:
    """Plain-data message record for transcript rendering."""

    created_at: datetime
    author_name: str
    author_id: int
    content: str = ""
    attachments: tuple[TranscriptAttachment, ...] = ()
    embed_titles: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TranscriptSummarySpec:
    """Pure representation of the summary embed posted alongside a transcript (Q5)."""

    title: str
    description: str
    fields: tuple[tuple[str, str, bool], ...]
    footer: str | None = None


# --- Validation & formatting -------------------------------------------------


def validate_type_key(raw: str) -> str:
    """Validate and normalize a ticket type slug (2–20 lowercase letters, digits, hyphens)."""
    key = raw.strip().lower()
    if len(key) < TYPE_KEY_MIN_LENGTH or len(key) > TYPE_KEY_MAX_LENGTH:
        raise TicketValidationError(
            f"Type key must be {TYPE_KEY_MIN_LENGTH}–{TYPE_KEY_MAX_LENGTH} characters long."
        )
    if not _KEY_RE.match(key):
        raise TicketValidationError(
            "Type key must use only lowercase letters, digits, and hyphens, "
            "and must start and end with a letter or digit."
        )
    return key


def validate_type_label(raw: str) -> str:
    label = raw.strip()
    if not label:
        raise TicketValidationError("Type label cannot be empty.")
    if len(label) > TYPE_LABEL_MAX_LENGTH:
        raise TicketValidationError(
            f"Type label must be at most {TYPE_LABEL_MAX_LENGTH} characters."
        )
    return label


def validate_type_description(raw: str | None) -> str:
    text = (raw or "").strip()
    if len(text) > TYPE_DESCRIPTION_MAX_LENGTH:
        raise TicketValidationError(
            f"Description must be at most {TYPE_DESCRIPTION_MAX_LENGTH} characters."
        )
    return text


def validate_welcome_message(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise TicketValidationError("Welcome message cannot be empty.")
    if len(text) > WELCOME_MESSAGE_MAX_LENGTH:
        raise TicketValidationError(
            f"Welcome message must be at most {WELCOME_MESSAGE_MAX_LENGTH} characters."
        )
    return text


def format_ticket_channel_name(type_key: str, number: int) -> str:
    """Format a ticket channel name as ``{type}-{number:04d}`` (T6)."""
    if number <= 0:
        raise TicketValidationError("Ticket number must be positive.")
    key = validate_type_key(type_key)
    return f"{key}-{number:04d}"


# --- Rule resolution & parsing ----------------------------------------------


def resolve_rules(
    server_defaults: TicketRuleLayer | None = None,
    type_overrides: TicketRuleLayer | None = None,
) -> ResolvedTicketRules:
    """Resolve effective ticket rules: type override -> server default -> built-in.

    On ``type_overrides``, ``inactivity_close_hours == 0`` explicitly disables
    inactivity auto-close for that type, overriding any server default.
    """
    srv = server_defaults or TicketRuleLayer()
    ovr = type_overrides or TicketRuleLayer()

    max_open = (
        ovr.max_open_per_user
        if ovr.max_open_per_user is not None
        else (
            srv.max_open_per_user
            if srv.max_open_per_user is not None
            else DEFAULT_MAX_OPEN_PER_USER
        )
    )
    opener_can_close = (
        ovr.opener_can_close
        if ovr.opener_can_close is not None
        else (
            srv.opener_can_close if srv.opener_can_close is not None else DEFAULT_OPENER_CAN_CLOSE
        )
    )
    require_close_reason = (
        ovr.require_close_reason
        if ovr.require_close_reason is not None
        else (
            srv.require_close_reason
            if srv.require_close_reason is not None
            else DEFAULT_REQUIRE_CLOSE_REASON
        )
    )

    if ovr.inactivity_close_hours is not None:
        inactivity_hours = None if ovr.inactivity_close_hours == 0 else ovr.inactivity_close_hours
    elif srv.inactivity_close_hours is not None:
        inactivity_hours = None if srv.inactivity_close_hours == 0 else srv.inactivity_close_hours
    else:
        inactivity_hours = DEFAULT_INACTIVITY_CLOSE_HOURS

    transcripts_enabled = (
        ovr.transcripts_enabled
        if ovr.transcripts_enabled is not None
        else (
            srv.transcripts_enabled
            if srv.transcripts_enabled is not None
            else DEFAULT_TRANSCRIPTS_ENABLED
        )
    )
    transcript_channel_id = (
        ovr.transcript_channel_id
        if ovr.transcript_channel_id is not None
        else (
            srv.transcript_channel_id
            if srv.transcript_channel_id is not None
            else DEFAULT_TRANSCRIPT_CHANNEL_ID
        )
    )
    dm_transcript = (
        ovr.dm_transcript_to_opener
        if ovr.dm_transcript_to_opener is not None
        else (
            srv.dm_transcript_to_opener
            if srv.dm_transcript_to_opener is not None
            else DEFAULT_DM_TRANSCRIPT_TO_OPENER
        )
    )
    welcome_message = (
        ovr.welcome_message
        if ovr.welcome_message is not None
        else (srv.welcome_message if srv.welcome_message is not None else DEFAULT_WELCOME_MESSAGE)
    )

    return ResolvedTicketRules(
        max_open_per_user=max_open,
        opener_can_close=opener_can_close,
        require_close_reason=require_close_reason,
        inactivity_close_hours=inactivity_hours,
        transcripts_enabled=transcripts_enabled,
        transcript_channel_id=transcript_channel_id,
        dm_transcript_to_opener=dm_transcript,
        welcome_message=welcome_message,
    )


def _parse_bool(raw: str) -> bool:
    text = raw.strip().lower()
    if text in {"true", "yes", "on", "1", "enable", "enabled"}:
        return True
    if text in {"false", "no", "off", "0", "disable", "disabled"}:
        return False
    raise TicketValidationError("Expected `true`/`false` (or `on`/`off`, `yes`/`no`).")


def parse_rule_value(
    rule: str,
    raw: str,
    *,
    is_override: bool,
) -> Any:
    """Parse a user-supplied value for ``/tickets rules``.

    When ``is_override`` is True, ``"inherit"`` returns ``None`` so the caller
    clears the per-type override.
    """
    if rule not in RULE_NAMES:
        raise TicketValidationError(f"Unknown rule `{rule}`.")

    stripped = raw.strip()
    lower = stripped.lower()

    if is_override and lower == "inherit":
        return None

    if rule == "max_open_per_user":
        if lower in {"unlimited", "none", "off"}:
            return 0
        try:
            value = int(stripped)
        except ValueError as exc:
            raise TicketValidationError("Enter a whole number `0` (unlimited) or greater.") from exc
        if value < 0 or value > 50:
            raise TicketValidationError("`max_open_per_user` must be between 0 and 50.")
        return value

    if rule in {
        "opener_can_close",
        "require_close_reason",
        "transcripts_enabled",
        "dm_transcript_to_opener",
    }:
        return _parse_bool(stripped)

    if rule == "inactivity_close_hours":
        if lower in {"off", "none", "disable", "disabled", "0"}:
            return 0 if is_override else None
        cleaned = lower.removesuffix("h").strip()
        try:
            hours = int(cleaned)
        except ValueError as exc:
            raise TicketValidationError("Enter a positive number of hours, or `off`.") from exc
        if hours < 1 or hours > 24 * 365:
            raise TicketValidationError(
                "`inactivity_close_hours` must be between 1 and 8760 hours (or `off`)."
            )
        return hours

    if rule == "transcript_channel_id":
        if lower in {"none", "off", "clear"}:
            return None
        match = _CHANNEL_MENTION_RE.match(stripped)
        candidate = match.group(1) if match else stripped
        if not candidate.isdigit():
            raise TicketValidationError("Provide a channel mention (e.g. `#transcripts`) or ID.")
        return int(candidate)

    if rule == "welcome_message":
        if lower in {"default", "reset"} and not is_override:
            return None
        return validate_welcome_message(stripped)

    raise TicketValidationError(f"Unhandled rule `{rule}`.")


# --- Access & permission planning -------------------------------------------


def can_open_ticket(
    member_role_ids: Collection[int],
    open_role_ids: Collection[int],
    *,
    is_guild_owner: bool = False,
) -> bool:
    """Return True if the member may open a ticket of this type (T2)."""
    if is_guild_owner:
        return True
    if not open_role_ids:
        return True  # Empty open_role_ids means @everyone.
    return bool(set(member_role_ids) & set(open_role_ids))


def can_manage_ticket(
    member_role_ids: Collection[int],
    manage_role_ids: Collection[int],
    *,
    is_guild_owner: bool = False,
) -> bool:
    """Return True if the member holds a manage role for this ticket type (T3)."""
    if is_guild_owner:
        return True
    if not manage_role_ids:
        return False
    return bool(set(member_role_ids) & set(manage_role_ids))


def can_close_ticket(
    user_id: int,
    member_role_ids: Collection[int],
    *,
    opener_user_id: int | None,
    manage_role_ids: Collection[int],
    opener_can_close: bool,
    is_guild_owner: bool = False,
) -> bool:
    """Return True if ``user_id`` may close this ticket right now (Q3, section 7)."""
    if can_manage_ticket(member_role_ids, manage_role_ids, is_guild_owner=is_guild_owner):
        return True
    return opener_can_close and opener_user_id is not None and user_id == opener_user_id


OPENER_ALLOW_PERMS: frozenset[str] = frozenset(
    {"view_channel", "send_messages", "read_message_history", "attach_files"}
)
MANAGER_ALLOW_PERMS: frozenset[str] = frozenset(
    {"view_channel", "send_messages", "read_message_history", "attach_files", "manage_messages"}
)
BOT_ALLOW_PERMS: frozenset[str] = frozenset(
    {
        "view_channel",
        "send_messages",
        "read_message_history",
        "attach_files",
        "embed_links",
        "manage_channels",
        "manage_messages",
        "manage_permissions",
    }
)


def build_ticket_overwrite_plan(
    *,
    guild_id: int,
    bot_user_id: int,
    opener_user_id: int | None,
    manage_role_ids: Collection[int],
    added_user_ids: Collection[int] = (),
) -> TicketOverwritePlan:
    """Build the exact permission-overwrite plan for a ticket channel (T3, Q2, section 8.1)."""
    entries: list[OverwriteEntry] = [
        OverwriteEntry(
            target_kind="everyone",
            target_id=guild_id,
            allow=frozenset(),
            deny=frozenset({"view_channel"}),
        ),
        OverwriteEntry(
            target_kind="bot",
            target_id=bot_user_id,
            allow=BOT_ALLOW_PERMS,
            deny=frozenset(),
        ),
    ]

    seen_roles: set[int] = set()
    for role_id in manage_role_ids:
        if role_id == guild_id or role_id in seen_roles:
            continue
        seen_roles.add(role_id)
        entries.append(
            OverwriteEntry(
                target_kind="role",
                target_id=role_id,
                allow=MANAGER_ALLOW_PERMS,
                deny=frozenset(),
            )
        )

    seen_members: set[int] = {bot_user_id}
    if opener_user_id is not None and opener_user_id not in seen_members:
        seen_members.add(opener_user_id)
        entries.append(
            OverwriteEntry(
                target_kind="member",
                target_id=opener_user_id,
                allow=OPENER_ALLOW_PERMS,
                deny=frozenset(),
            )
        )

    for uid in added_user_ids:
        if uid in seen_members:
            continue
        seen_members.add(uid)
        entries.append(
            OverwriteEntry(
                target_kind="member",
                target_id=uid,
                allow=OPENER_ALLOW_PERMS,
                deny=frozenset(),
            )
        )

    return TicketOverwritePlan(entries=tuple(entries))


# --- Inactivity evaluation ---------------------------------------------------


def evaluate_inactivity(
    last_activity_at: datetime,
    now_utc: datetime,
    inactivity_close_hours: int | None,
    *,
    already_warned: bool = False,
) -> InactivityAction:
    """Decide whether an open ticket should warn (75%) or auto-close (100%)."""
    if inactivity_close_hours is None or inactivity_close_hours <= 0:
        return InactivityAction.NONE

    last = (
        last_activity_at.replace(tzinfo=UTC)
        if last_activity_at.tzinfo is None
        else last_activity_at.astimezone(UTC)
    )
    now = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    elapsed = (now - last).total_seconds()
    window = inactivity_close_hours * 3600.0

    if elapsed >= window:
        return InactivityAction.CLOSE
    if not already_warned and elapsed >= window * INACTIVITY_WARN_FRACTION:
        return InactivityAction.WARN
    return InactivityAction.NONE


def ticket_retention_cutoff(now_utc: datetime) -> datetime:
    """Return the cutoff timestamp before which closed tickets are purged (365 days)."""
    moment = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    return moment - timedelta(days=TICKET_RETENTION_DAYS)


# --- Transcript rendering (Q4, Q5, section 8.3) ------------------------------


def format_file_size(num_bytes: int) -> str:
    """Format a byte count as human-readable B / KB / MB / GB."""
    if num_bytes < 0:
        num_bytes = 0
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.1f} GB"


def _fmt_utc(dt: datetime | None) -> str:
    if dt is None:
        return "unknown"
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return aware.strftime("%Y-%m-%d %H:%M:%S UTC")


def render_transcript(
    *,
    ticket_name: str,
    type_label: str,
    guild_name: str,
    opener_label: str,
    closer_label: str,
    opened_at: datetime,
    closed_at: datetime,
    reason: str | None,
    messages: list[TranscriptMessage],
    max_bytes: int = TRANSCRIPT_MAX_BYTES,
) -> str:
    """Render a plain-text UTF-8 transcript (Q4, Q5).

    Attachments are listed by filename and size only; no CDN URLs are emitted.
    Output is capped to ``max_bytes`` UTF-8 bytes so Discord never rejects the file.
    """
    header_lines = [
        f"Ticket Transcript: #{ticket_name}",
        f"Server: {guild_name}",
        f"Type: {type_label}",
        f"Opened by: {opener_label}",
        f"Closed by: {closer_label}",
        f"Opened at: {_fmt_utc(opened_at)}",
        f"Closed at: {_fmt_utc(closed_at)}",
        f"Reason: {reason or '(none)'}",
        f"Messages: {len(messages)}",
        "=" * 60,
        "",
    ]
    header = "\n".join(header_lines)

    if not messages:
        return header + "(No messages in this ticket.)\n"

    truncation_notice = "\n... [Transcript truncated to fit Discord file size limit] ...\n"
    notice_bytes = len(truncation_notice.encode("utf-8"))

    chunks: list[str] = [header]
    used_bytes = len(header.encode("utf-8"))
    truncated = False

    for msg in messages:
        ts = _fmt_utc(msg.created_at)
        body = msg.content.replace("\r\n", "\n") if msg.content else ""
        lines = [
            f"[{ts}] {msg.author_name} ({msg.author_id}): {body}"
            if body
            else f"[{ts}] {msg.author_name} ({msg.author_id}):"
        ]
        for att in msg.attachments:
            lines.append(f"  [attachment] {att.filename} ({format_file_size(att.size)})")
        for title in msg.embed_titles:
            if title:
                lines.append(f"  [embed] {title}")
        entry = "\n".join(lines) + "\n"
        entry_bytes = len(entry.encode("utf-8"))

        if used_bytes + entry_bytes + notice_bytes > max_bytes:
            # If even a single huge message overflows, include as much of it as fits.
            remaining = max_bytes - used_bytes - notice_bytes
            if remaining > 0:
                encoded = entry.encode("utf-8")[:remaining]
                chunks.append(encoded.decode("utf-8", errors="ignore"))
            chunks.append(truncation_notice)
            truncated = True
            break

        chunks.append(entry)
        used_bytes += entry_bytes

    if not truncated:
        return "".join(chunks)
    return "".join(chunks)


def build_transcript_summary_spec(
    *,
    ticket_name: str,
    type_label: str,
    number: int,
    opener_user_id: int | None,
    closer_user_id: int | None,
    opened_at: datetime,
    closed_at: datetime,
    reason: str | None,
    message_count: int,
    auto_closed: bool = False,
) -> TranscriptSummarySpec:
    """Build a Discord-safe summary embed spec for a closed ticket (Q5)."""
    opener_text = f"<@{opener_user_id}>" if opener_user_id is not None else "Unknown"
    if auto_closed:
        closer_text = "System (inactivity)"
    elif closer_user_id is not None:
        closer_text = f"<@{closer_user_id}>"
    else:
        closer_text = "System"

    fields: list[tuple[str, str, bool]] = [
        ("Type", truncate_text(type_label, EMBED_FIELD_LIMIT), True),
        ("Number", f"#{number:04d}", True),
        ("Messages", str(message_count), True),
        ("Opener", opener_text, True),
        ("Closed by", closer_text, True),
        ("Opened", relative_timestamp(opened_at), True),
        ("Closed", relative_timestamp(closed_at), True),
    ]
    if reason:
        fields.append(("Reason", truncate_text(reason, EMBED_FIELD_LIMIT), False))

    title = truncate_text(f"Ticket Closed — #{ticket_name}", 256)
    description = truncate_text(
        f"Transcript for **#{ticket_name}** ({type_label}) is attached as a `.txt` file.",
        EMBED_DESCRIPTION_LIMIT,
    )
    return TranscriptSummarySpec(
        title=title,
        description=description,
        fields=tuple(fields),
        footer=f"Ticket #{number:04d}",
    )
