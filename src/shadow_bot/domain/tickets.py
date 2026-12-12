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
CLOSE_CLAIM_LEASE_SECONDS = 120
CHANNEL_CREATE_TIMEOUT_SECONDS = 15.0
CATEGORY_MAX_CHANNELS = 50
MAX_ADDED_MEMBERS_PER_TICKET = 10
TRANSCRIPT_MAX_BYTES = 7_500_000  # Safely under Discord's 8 MiB standard upload limit.
TRANSCRIPT_FILESIZE_SAFETY_MARGIN = 512 * 1024  # 512 KiB safety margin under guild.filesize_limit.
TRANSCRIPT_MAX_FILES_PER_MESSAGE = 10

# Field limits.
TYPE_KEY_MIN_LENGTH = 2
TYPE_KEY_MAX_LENGTH = 20
TYPE_LABEL_MAX_LENGTH = 80
TYPE_DESCRIPTION_MAX_LENGTH = 200
WELCOME_MESSAGE_MAX_LENGTH = 1000
CLOSE_REASON_MAX_LENGTH = 500
PANEL_MAX_BUTTONS = 5
PANEL_MAX_SELECT_OPTIONS = 25
PANEL_MAX_SELECTS_PER_MESSAGE = 5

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


class TicketCloseKind(StrEnum):
    MANUAL = "manual"
    AUTO_INACTIVE = "auto_inactive"
    CHANNEL_MISSING = "channel_missing"


class InactivityAction(StrEnum):
    NONE = "none"
    WARN = "warn"
    CLOSE = "close"


class TicketValidationError(ValueError):
    """Raised when a ticket type key, label, or rule value is invalid."""


class TicketMemberLimitError(TicketValidationError):
    """Raised when a ticket already has the maximum number of added members."""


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
OPENER_READONLY_ALLOW_PERMS: frozenset[str] = frozenset(
    {"view_channel", "read_message_history", "attach_files"}
)
OPENER_READONLY_DENY_PERMS: frozenset[str] = frozenset({"send_messages"})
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
TRANSCRIPT_BOT_ALLOW_PERMS: frozenset[str] = frozenset(
    {
        "view_channel",
        "send_messages",
        "embed_links",
        "attach_files",
        "read_message_history",
    }
)
TRANSCRIPT_VIEWER_ALLOW_PERMS: frozenset[str] = frozenset({"view_channel", "read_message_history"})


def build_ticket_overwrite_plan(
    *,
    guild_id: int,
    bot_user_id: int,
    opener_user_id: int | None,
    manage_role_ids: Collection[int],
    added_user_ids: Collection[int] = (),
    read_only: bool = False,
) -> TicketOverwritePlan:
    """Build the exact permission-overwrite plan for a ticket channel (T3, Q2, section 8.1).

    When ``read_only`` is True (ticket is in ``closing`` status), the opener and
    added members are granted view-only access with ``send_messages=False``.
    """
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

    member_allow = OPENER_READONLY_ALLOW_PERMS if read_only else OPENER_ALLOW_PERMS
    member_deny = OPENER_READONLY_DENY_PERMS if read_only else frozenset()

    seen_members: set[int] = {bot_user_id}
    if opener_user_id is not None and opener_user_id not in seen_members:
        seen_members.add(opener_user_id)
        entries.append(
            OverwriteEntry(
                target_kind="member",
                target_id=opener_user_id,
                allow=member_allow,
                deny=member_deny,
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
                allow=member_allow,
                deny=member_deny,
            )
        )

    return TicketOverwritePlan(entries=tuple(entries))


def build_transcript_overwrite_plan(
    *,
    guild_id: int,
    bot_user_id: int,
    guild_owner_id: int | None,
    manage_tickets_role_ids: Collection[int],
) -> TicketOverwritePlan:
    """Build the desired overwrite plan for the setup-created transcript channel."""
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
            allow=TRANSCRIPT_BOT_ALLOW_PERMS,
            deny=frozenset(),
        ),
    ]

    if guild_owner_id is not None and guild_owner_id != bot_user_id:
        entries.append(
            OverwriteEntry(
                target_kind="member",
                target_id=guild_owner_id,
                allow=TRANSCRIPT_VIEWER_ALLOW_PERMS,
                deny=frozenset(),
            )
        )

    seen_roles: set[int] = set()
    for role_id in manage_tickets_role_ids:
        if role_id == guild_id or role_id in seen_roles:
            continue
        seen_roles.add(role_id)
        entries.append(
            OverwriteEntry(
                target_kind="role",
                target_id=role_id,
                allow=TRANSCRIPT_VIEWER_ALLOW_PERMS,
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


def compute_transcript_part_limit(guild_filesize_limit: int | None) -> int:
    """Compute a safe per-file byte ceiling under ``guild.filesize_limit``."""
    if not isinstance(guild_filesize_limit, int) or guild_filesize_limit <= 0:
        return TRANSCRIPT_MAX_BYTES
    margin = min(TRANSCRIPT_FILESIZE_SAFETY_MARGIN, max(256, guild_filesize_limit // 8))
    return max(1024, guild_filesize_limit - margin)


def _format_transcript_entry(msg: TranscriptMessage) -> str:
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
    return "\n".join(lines) + "\n"


def _split_utf8_text(text: str, max_bytes: int) -> list[str]:
    """Split ``text`` into UTF-8 chunks each <= ``max_bytes`` without dropping characters."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    chunks: list[str] = []
    encoded = text.encode("utf-8")
    start = 0
    total = len(encoded)
    while start < total:
        end = min(start + max_bytes, total)
        # Back up to a valid UTF-8 character boundary if we landed on a continuation byte.
        while end > start and end < total and (encoded[end] & 0xC0) == 0x80:
            end -= 1
        if end == start:
            # Edge case: max_bytes < 4 and multi-byte char; advance to end of this character.
            end = start + 1
            while end < total and (encoded[end] & 0xC0) == 0x80:
                end += 1
        chunks.append(encoded[start:end].decode("utf-8"))
        start = end
    return chunks


def render_transcript_parts(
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
    message_content_unavailable: bool = False,
) -> list[str]:
    """Render a complete UTF-8 transcript split across 1+ parts, never truncating messages.

    Attachments are listed by filename and size only; no CDN URLs are emitted.
    Every returned part is at most ``max_bytes`` UTF-8 bytes.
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
    ]
    if message_content_unavailable:
        header_lines.append("Note: message content unavailable (intent disabled)")
    header_lines.extend(["=" * 60, ""])
    header = "\n".join(header_lines)

    if not messages:
        full_empty = header + "(No messages in this ticket.)\n"
        if len(full_empty.encode("utf-8")) <= max_bytes:
            return [full_empty]
        return _split_utf8_text(full_empty, max_bytes)

    parts: list[str] = []
    current_chunks: list[str] = []
    current_bytes = 0

    def _start_new_part(part_index: int) -> None:
        nonlocal current_chunks, current_bytes
        if part_index == 1:
            prefix = header
        else:
            prefix = f"Ticket Transcript: #{ticket_name} (Part {part_index})\n" + "=" * 60 + "\n"
        prefix_bytes = len(prefix.encode("utf-8"))
        if prefix_bytes >= max_bytes:
            # Degenerate tiny max_bytes: emit header split cleanly first.
            for piece in _split_utf8_text(prefix, max_bytes):
                parts.append(piece)
            current_chunks = []
            current_bytes = 0
        else:
            current_chunks = [prefix]
            current_bytes = prefix_bytes

    def _flush_part() -> None:
        nonlocal current_chunks, current_bytes
        if current_chunks:
            parts.append("".join(current_chunks))
            current_chunks = []
            current_bytes = 0

    _start_new_part(1)

    for msg in messages:
        entry = _format_transcript_entry(msg)
        entry_bytes = len(entry.encode("utf-8"))

        if current_bytes + entry_bytes <= max_bytes:
            current_chunks.append(entry)
            current_bytes += entry_bytes
            continue

        # Start a fresh part if the current one already has content.
        if current_chunks:
            _flush_part()
            _start_new_part(len(parts) + 1)

        if current_bytes + entry_bytes <= max_bytes:
            current_chunks.append(entry)
            current_bytes += entry_bytes
            continue

        # Single message exceeds a part's remaining capacity: split at UTF-8 boundaries.
        remaining_text = entry
        while remaining_text:
            avail = max_bytes - current_bytes
            if avail <= 0:
                _flush_part()
                _start_new_part(len(parts) + 1)
                avail = max_bytes - current_bytes
            pieces = _split_utf8_text(remaining_text, avail)
            first = pieces[0]
            current_chunks.append(first)
            current_bytes += len(first.encode("utf-8"))
            remaining_text = "".join(pieces[1:])
            if remaining_text:
                _flush_part()
                _start_new_part(len(parts) + 1)

    _flush_part()
    return parts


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
    message_content_unavailable: bool = False,
) -> str:
    """Render a complete single-string plain-text UTF-8 transcript (no truncation)."""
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
    ]
    if message_content_unavailable:
        header_lines.append("Note: message content unavailable (intent disabled)")
    header_lines.extend(["=" * 60, ""])
    header = "\n".join(header_lines)

    if not messages:
        return header + "(No messages in this ticket.)\n"

    chunks = [header]
    for msg in messages:
        chunks.append(_format_transcript_entry(msg))
    return "".join(chunks)


def format_panel_description(
    type_entries: list[tuple[str | None, str, str]],
    *,
    max_length: int = EMBED_DESCRIPTION_LIMIT,
) -> str:
    """Build a Discord-safe panel embed description budgeted to ``max_length`` characters."""
    intro = "Need help? Use the controls below to open a private support channel.\n\n"
    if not type_entries:
        return intro.strip()

    budget = max_length - len(intro)
    # First try with full descriptions; if over budget, shrink per-type descriptions proportionally.
    lines: list[str] = []
    for emoji, label, desc in type_entries:
        prefix = f"{emoji} " if emoji else ""
        desc_part = f" — {desc}" if desc else ""
        lines.append(f"• {prefix}**{label}**{desc_part}")

    body = "\n".join(lines)
    if len(body) <= budget:
        return intro + body

    # Tighter budget: cap each description to fit all types where possible.
    per_item_budget = max(20, (budget // len(type_entries)) - 1)
    compact_lines: list[str] = []
    for emoji, label, desc in type_entries:
        prefix = f"{emoji} " if emoji else ""
        head = f"• {prefix}**{label}**"
        if desc and len(head) + 4 < per_item_budget:
            avail_desc = per_item_budget - len(head) - 3
            compact_lines.append(f"{head} — {truncate_text(desc, avail_desc)}")
        else:
            compact_lines.append(truncate_text(head, per_item_budget))

    compact_body = "\n".join(compact_lines)
    if len(compact_body) <= budget:
        return intro + compact_body

    return truncate_text(intro + compact_body, max_length)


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
    part_count: int = 1,
    message_content_unavailable: bool = False,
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
    if part_count > 1:
        fields.append(("Transcript parts", str(part_count), True))
    if message_content_unavailable:
        fields.append(
            ("Note", "Message content unavailable (message-content intent disabled).", False)
        )
    if reason:
        fields.append(("Reason", truncate_text(reason, EMBED_FIELD_LIMIT), False))

    title = truncate_text(f"Ticket Closed — #{ticket_name}", 256)
    file_desc = (
        f"attached across **{part_count}** `.txt` parts"
        if part_count > 1
        else "attached as a `.txt` file"
    )
    description = truncate_text(
        f"Transcript for **#{ticket_name}** ({type_label}) is {file_desc}.",
        EMBED_DESCRIPTION_LIMIT,
    )
    return TranscriptSummarySpec(
        title=title,
        description=description,
        fields=tuple(fields),
        footer=f"Ticket #{number:04d}",
    )
