"""Pure audit & server-event logging rules, category registry, and formatters.

Zero Discord or SQLAlchemy imports so every policy decision (D1–D5), retention
boundary, bot-message abbreviation, embed truncation, and search line formatter
can be tested deterministically.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.durations import relative_timestamp
from shadow_bot.domain.history import AUDIT_EVENT_TYPES, AuditRow, format_audit_line


class LogCategory(StrEnum):
    """Extensible registry keys for audit & server-event logging."""

    BOT_ACTIONS = "bot_actions"
    MEMBERS = "members"
    MODERATION = "moderation"
    MESSAGES = "messages"
    SERVER = "server"
    VOICE = "voice"


class MessageContentMode(StrEnum):
    """Per-guild policy for where full edited/deleted message text lives (D2)."""

    CHANNEL = "channel"
    DATABASE = "database"


# Fixed database retention windows (D3 — not per-guild).
SERVER_LOG_RETENTION_DAYS = 15
AUDIT_EVENT_RETENTION_DAYS = 365

# Truncation & operational limits.
BOT_MESSAGE_MAX_CHARS = 100
SEARCH_MESSAGE_PREVIEW_CHARS = 200
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_LIMIT = 1024
OUTBOX_BATCH_SIZE = 25
OUTBOX_MAX_BATCHES_PER_TICK = 10
OUTBOX_MAX_ATTEMPTS = 3
PURGE_BATCH_SIZE = 5000
DEFAULT_SETUP_CHANNEL_NAME = "audit-logs"
SETTINGS_CACHE_TTL_SECONDS = 60.0
DEFAULT_MESSAGE_CACHE_SIZE = 5000

BOT_ACTION_NEW_EVENT_TYPES: tuple[str, ...] = (
    "logging_config_changed",
    "media_requested",
    "media_issue_reported",
    "store_purchase",
    "store_use",
    "store_use_refunded",
    "ticket_opened",
    "ticket_closed",
    "ticket_member_added",
    "ticket_member_removed",
    "ticket_config_changed",
    "ticket_auto_closed",
)


@dataclass(frozen=True, slots=True)
class CategorySpec:
    """Metadata describing one logging category."""

    key: LogCategory
    label: str
    description: str
    default_enabled: bool
    storage_always_on: bool = False
    event_types: tuple[str, ...] = ()


CATEGORY_REGISTRY: dict[LogCategory, CategorySpec] = {
    LogCategory.BOT_ACTIONS: CategorySpec(
        key=LogCategory.BOT_ACTIONS,
        label="Bot actions",
        description="Economy, permissions, games, media requests, and logging config changes.",
        default_enabled=True,
        storage_always_on=True,
        event_types=AUDIT_EVENT_TYPES + BOT_ACTION_NEW_EVENT_TYPES,
    ),
    LogCategory.MEMBERS: CategorySpec(
        key=LogCategory.MEMBERS,
        label="Members",
        description="Member joins, leaves, nickname changes, and role updates.",
        default_enabled=True,
        event_types=(
            "member_join",
            "member_leave",
            "member_nick_change",
            "member_roles_change",
        ),
    ),
    LogCategory.MODERATION: CategorySpec(
        key=LogCategory.MODERATION,
        label="Moderation",
        description="Bans, unbans, kicks, and timeouts (with Discord audit log actor/reason).",
        default_enabled=True,
        event_types=(
            "member_ban",
            "member_unban",
            "member_kick",
            "member_timeout",
            "member_timeout_removed",
        ),
    ),
    LogCategory.MESSAGES: CategorySpec(
        key=LogCategory.MESSAGES,
        label="Messages",
        description="Message edits, deletes, and bulk deletes.",
        default_enabled=False,
        event_types=(
            "message_edit",
            "message_delete",
            "message_bulk_delete",
        ),
    ),
    LogCategory.SERVER: CategorySpec(
        key=LogCategory.SERVER,
        label="Server",
        description="Channel and role creations, deletions, and updates.",
        default_enabled=False,
        event_types=(
            "channel_create",
            "channel_delete",
            "channel_update",
            "role_create",
            "role_delete",
            "role_update",
        ),
    ),
    LogCategory.VOICE: CategorySpec(
        key=LogCategory.VOICE,
        label="Voice",
        description="Voice channel joins, leaves, and moves.",
        default_enabled=False,
        event_types=(
            "voice_join",
            "voice_leave",
            "voice_move",
        ),
    ),
}

#: D1: Categories enabled by default for guilds that have never configured logging.
DEFAULT_ENABLED_CATEGORIES: frozenset[LogCategory] = frozenset(
    spec.key for spec in CATEGORY_REGISTRY.values() if spec.default_enabled
)

DEFAULT_ENABLED_CATEGORY_VALUES: tuple[str, ...] = tuple(
    spec.key.value for spec in CATEGORY_REGISTRY.values() if spec.default_enabled
)

EVENT_TYPE_TO_CATEGORY: dict[str, LogCategory] = {
    event_type: spec.key for spec in CATEGORY_REGISTRY.values() for event_type in spec.event_types
}

ALL_EVENT_TYPES: tuple[str, ...] = tuple(
    event_type for spec in CATEGORY_REGISTRY.values() for event_type in spec.event_types
)

DEFAULT_CURRENCY_STYLE = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")


@dataclass(frozen=True, slots=True)
class LogFileAttachment:
    """Pure representation of a UTF-8 text file attached alongside a log embed."""

    filename: str
    content: str


@dataclass(frozen=True, slots=True)
class LogEmbedSpec:
    """Pure representation of a Discord embed for channel posting."""

    title: str
    description: str
    fields: tuple[tuple[str, str, bool], ...] = ()
    color_kind: str = "info"
    footer: str | None = None
    attachment: LogFileAttachment | None = None


@dataclass(frozen=True, slots=True)
class UnifiedAuditEntry:
    """One row returned by `/audit search`, from either `audit_events` or `server_log_events`."""

    source: str  # "bot_action" or "server_event"
    category: str
    event_type: str
    created_at: datetime
    actor_user_id: int | None = None
    subject_user_id: int | None = None
    channel_id: int | None = None
    succeeded: bool = True
    details: dict[str, Any] = None  # type: ignore[assignment]
    content: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.details is None:
            object.__setattr__(self, "details", {})


def get_category_spec(category: LogCategory | str) -> CategorySpec:
    key = category if isinstance(category, LogCategory) else LogCategory(category)
    return CATEGORY_REGISTRY[key]


def category_for_event_type(event_type: str) -> LogCategory | None:
    return EVENT_TYPE_TO_CATEGORY.get(event_type)


def is_category_enabled(category: LogCategory | str, enabled_categories: Collection[str]) -> bool:
    key = category.value if isinstance(category, LogCategory) else category
    return key in enabled_categories


def is_channel_ignored(channel_id: int | None, ignored_channel_ids: Collection[int]) -> bool:
    return channel_id is not None and channel_id in ignored_channel_ids


def retention_cutoffs(now_utc: datetime) -> tuple[datetime, datetime]:
    """Return ``(server_log_cutoff, audit_event_cutoff)`` for D3 retention purges."""
    moment = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    return (
        moment - timedelta(days=SERVER_LOG_RETENTION_DAYS),
        moment - timedelta(days=AUDIT_EVENT_RETENTION_DAYS),
    )


def truncate_text(text: str, max_length: int) -> str:
    """Truncate ``text`` to at most ``max_length`` characters using ``…``."""
    if max_length <= 0:
        return ""
    if len(text) <= max_length:
        return text
    if max_length == 1:
        return "…"
    return text[: max_length - 1] + "…"


def abbreviate_bot_text(text: str | None, *, max_chars: int = BOT_MESSAGE_MAX_CHARS) -> str | None:
    """Abbreviate bot message text to ``max_chars`` characters plus ``…`` (D4)."""
    if text is None:
        return None
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


def abbreviate_bot_message_content(content: dict[str, Any] | None) -> dict[str, Any] | None:
    """Apply D4 bot-message abbreviation to a message content payload.

    Truncates text fields to 100 characters plus ``…`` and collapses attachment
    URLs down to an integer count.
    """
    if content is None:
        return None

    result: dict[str, Any] = {}
    for key, value in content.items():
        if key in {"content", "before", "after"} and isinstance(value, str):
            result[key] = abbreviate_bot_text(value)
        elif key == "attachments" and isinstance(value, list):
            result["attachment_count"] = len(value)
        elif key == "attachments_before" and isinstance(value, list):
            result["attachments_before_count"] = len(value)
        elif key == "attachments_after" and isinstance(value, list):
            result["attachments_after_count"] = len(value)
        else:
            result[key] = value
    result["abbreviated"] = True
    return result


def content_for_storage(
    mode: MessageContentMode | str,
    content: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return the content payload to persist in ``server_log_events.content`` (D2).

    Full content is stored in the database only in ``database`` mode; ``channel``
    mode persists metadata only (``None``).
    """
    resolved = mode if isinstance(mode, MessageContentMode) else MessageContentMode(mode)
    if resolved is MessageContentMode.DATABASE and content is not None:
        return dict(content)
    return None


def render_message_content_fields(
    mode: MessageContentMode | str,
    event_type: str,
    content: dict[str, Any] | None,
    details: dict[str, Any],
) -> list[tuple[str, str]]:
    """Build embed fields for message events according to D2 content mode."""
    resolved = mode if isinstance(mode, MessageContentMode) else MessageContentMode(mode)

    if details.get("content_unavailable"):
        return [
            (
                "Content",
                "*Content unavailable (message not cached or message content intent disabled).*",
            )
        ]

    if event_type == "message_bulk_delete":
        return []

    if resolved is MessageContentMode.DATABASE:
        if content is not None or event_type in {"message_edit", "message_delete"}:
            return [("Content", "Content stored — see `/audit search`.")]
        return []

    # Channel mode: include full content (respecting Discord's 1024-char field limit).
    if not content:
        return []

    fields: list[tuple[str, str]] = []
    if event_type == "message_edit":
        before = content.get("before")
        after = content.get("after")
        fields.append(
            (
                "Before",
                truncate_text(str(before) if before else "*(empty)*", EMBED_FIELD_LIMIT),
            )
        )
        fields.append(
            (
                "After",
                truncate_text(str(after) if after else "*(empty)*", EMBED_FIELD_LIMIT),
            )
        )
    elif event_type == "message_delete":
        body = content.get("content")
        fields.append(
            (
                "Content",
                truncate_text(str(body) if body else "*(empty)*", EMBED_FIELD_LIMIT),
            )
        )

    attachment_count = content.get("attachment_count")
    attachments = content.get("attachments")
    if isinstance(attachment_count, int) and attachment_count > 0:
        word = "attachment" if attachment_count == 1 else "attachments"
        fields.append(("Attachments", f"{attachment_count} {word}"))
    elif isinstance(attachments, list) and attachments:
        joined = "\n".join(str(url) for url in attachments)
        fields.append(("Attachments", truncate_text(joined, EMBED_FIELD_LIMIT)))
    elif "attachments_before" in content or "attachments_after" in content:
        before_atts = [str(u) for u in (content.get("attachments_before") or ())]
        after_atts = [str(u) for u in (content.get("attachments_after") or ())]
        removed = [u for u in before_atts if u not in after_atts]
        added = [u for u in after_atts if u not in before_atts]
        att_parts: list[str] = []
        if removed:
            att_parts.append("Removed:\n" + "\n".join(removed))
        if added:
            att_parts.append("Added:\n" + "\n".join(added))
        if att_parts:
            fields.append(("Attachments", truncate_text("\n".join(att_parts), EMBED_FIELD_LIMIT)))
    elif "attachments_before_count" in content or "attachments_after_count" in content:
        before_cnt = int(content.get("attachments_before_count") or 0)
        after_cnt = int(content.get("attachments_after_count") or 0)
        fields.append(("Attachments", f"{before_cnt} → {after_cnt}"))

    return fields


def build_channel_mode_content_attachment(
    mode: MessageContentMode | str,
    event_type: str,
    content: dict[str, Any] | None,
    details: dict[str, Any],
) -> LogFileAttachment | None:
    """Return a UTF-8 ``.txt`` attachment when channel-mode content exceeds embed field limits.

    In ``channel`` mode (D2) the Discord post is the only complete copy of message
    text, so any ``before``/``after``/``content`` (or attachment list) longer than
    ``EMBED_FIELD_LIMIT`` is attached in full alongside the truncated embed preview.
    """
    resolved = mode if isinstance(mode, MessageContentMode) else MessageContentMode(mode)
    if resolved is not MessageContentMode.CHANNEL:
        return None
    if details.get("content_unavailable") or not content:
        return None
    if event_type not in {"message_edit", "message_delete"}:
        return None

    overflow = False
    sections: list[str] = []

    if event_type == "message_edit":
        before = content.get("before")
        after = content.get("after")
        before_str = str(before) if before else "(empty)"
        after_str = str(after) if after else "(empty)"
        if (before and len(str(before)) > EMBED_FIELD_LIMIT) or (
            after and len(str(after)) > EMBED_FIELD_LIMIT
        ):
            overflow = True
        sections.append(f"Before:\n{before_str}")
        sections.append(f"After:\n{after_str}")

        before_atts = content.get("attachments_before")
        after_atts = content.get("attachments_after")
        if isinstance(before_atts, list) or isinstance(after_atts, list):
            b_list = [str(u) for u in (before_atts or [])]
            a_list = [str(u) for u in (after_atts or [])]
            removed = [u for u in b_list if u not in a_list]
            added = [u for u in a_list if u not in b_list]
            att_parts: list[str] = []
            if removed:
                att_parts.append("Removed:\n" + "\n".join(removed))
            if added:
                att_parts.append("Added:\n" + "\n".join(added))
            if att_parts:
                joined = "\n".join(att_parts)
                if len(joined) > EMBED_FIELD_LIMIT:
                    overflow = True
                sections.append(f"Attachments:\n{joined}")
    else:  # message_delete
        body = content.get("content")
        body_str = str(body) if body else "(empty)"
        if body and len(str(body)) > EMBED_FIELD_LIMIT:
            overflow = True
        sections.append(f"Content:\n{body_str}")

        attachments = content.get("attachments")
        if isinstance(attachments, list) and attachments:
            joined = "\n".join(str(u) for u in attachments)
            if len(joined) > EMBED_FIELD_LIMIT:
                overflow = True
            sections.append(f"Attachments:\n{joined}")

    if not overflow:
        return None

    msg_id = details.get("message_id")
    filename = f"message-{msg_id}.txt" if msg_id is not None else "message-content.txt"
    return LogFileAttachment(filename=filename, content="\n\n".join(sections) + "\n")


def _user_ref(user_id: int | None, fallback: str = "Unknown") -> str:
    return f"<@{user_id}>" if user_id is not None else fallback


def _channel_ref(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id is not None else "unknown channel"


def _event_color_kind(event_type: str, *, succeeded: bool = True) -> str:
    if not succeeded:
        return "danger"
    if event_type in {
        "member_ban",
        "member_kick",
        "message_delete",
        "message_bulk_delete",
        "channel_delete",
        "role_delete",
        "member_leave",
        "voice_leave",
    }:
        return "danger"
    if event_type in {
        "member_timeout",
        "message_edit",
        "channel_update",
        "role_update",
        "member_nick_change",
        "member_roles_change",
        "voice_move",
    }:
        return "warning"
    if event_type in {
        "member_join",
        "member_unban",
        "member_timeout_removed",
        "channel_create",
        "role_create",
        "voice_join",
    }:
        return "success"
    return "info"


def build_server_event_embed_spec(
    *,
    category: LogCategory | str,
    event_type: str,
    actor_user_id: int | None,
    subject_user_id: int | None,
    channel_id: int | None,
    details: dict[str, Any],
    content: dict[str, Any] | None,
    content_mode: MessageContentMode | str,
) -> LogEmbedSpec:
    """Build a truncated, Discord-safe embed spec for a server event."""
    cat_spec = get_category_spec(category)
    title = event_type.replace("_", " ").title()
    lines: list[str] = []
    fields: list[tuple[str, str, bool]] = []

    if event_type == "member_join":
        lines.append(f"{_user_ref(subject_user_id)} joined the server.")
        if details.get("account_created_at"):
            lines.append(f"Account created: {details['account_created_at']}")
    elif event_type == "member_leave":
        name = details.get("username")
        who = _user_ref(subject_user_id)
        lines.append(f"{who}{f' ({name})' if name else ''} left the server.")
    elif event_type == "member_nick_change":
        before = details.get("before") or "*(none)*"
        after = details.get("after") or "*(none)*"
        lines.append(f"{_user_ref(subject_user_id)} nickname changed: `{before}` → `{after}`")
    elif event_type == "member_roles_change":
        added = [f"<@&{rid}>" for rid in details.get("added_role_ids", ())]
        removed = [f"<@&{rid}>" for rid in details.get("removed_role_ids", ())]
        lines.append(f"Updated roles for {_user_ref(subject_user_id)}.")
        if added:
            fields.append(("Added", truncate_text(", ".join(added), EMBED_FIELD_LIMIT), True))
        if removed:
            fields.append(("Removed", truncate_text(", ".join(removed), EMBED_FIELD_LIMIT), True))
    elif event_type in {
        "member_ban",
        "member_unban",
        "member_kick",
        "member_timeout",
        "member_timeout_removed",
    }:
        actor_text = (
            "unknown (missing View Audit Log)"
            if details.get("actor_unknown")
            else _user_ref(actor_user_id, "System")
        )
        lines.append(f"**Target:** {_user_ref(subject_user_id)}")
        lines.append(f"**Moderator:** {actor_text}")
        if details.get("until"):
            lines.append(f"**Until:** {details['until']}")
        if details.get("reason"):
            fields.append(
                ("Reason", truncate_text(str(details["reason"]), EMBED_FIELD_LIMIT), False)
            )
    elif event_type == "message_edit":
        author = _user_ref(subject_user_id)
        bot_tag = " [bot]" if details.get("is_bot") else ""
        lines.append(f"Message by {author}{bot_tag} edited in {_channel_ref(channel_id)}.")
        if details.get("message_id"):
            lines.append(f"Message ID: `{details['message_id']}`")
        for fname, fval in render_message_content_fields(
            content_mode, event_type, content, details
        ):
            fields.append((fname, truncate_text(fval, EMBED_FIELD_LIMIT), False))
    elif event_type == "message_delete":
        author = _user_ref(subject_user_id)
        bot_tag = " [bot]" if details.get("is_bot") else ""
        lines.append(f"Message by {author}{bot_tag} deleted in {_channel_ref(channel_id)}.")
        if details.get("message_id"):
            lines.append(f"Message ID: `{details['message_id']}`")
        for fname, fval in render_message_content_fields(
            content_mode, event_type, content, details
        ):
            fields.append((fname, truncate_text(fval, EMBED_FIELD_LIMIT), False))
    elif event_type == "message_bulk_delete":
        count = details.get("count", 0)
        lines.append(f"**{count}** messages bulk-deleted in {_channel_ref(channel_id)}.")
    elif event_type in {"channel_create", "channel_delete", "channel_update"}:
        name = details.get("name") or "channel"
        kind = details.get("channel_type") or ""
        kind_note = f" ({kind})" if kind else ""
        lines.append(f"Channel **#{name}**{kind_note} (`{channel_id}`).")
        changes = details.get("changes")
        if isinstance(changes, dict) and changes:
            diff_lines = [
                f"• **{k}**: `{v.get('before')}` → `{v.get('after')}`" for k, v in changes.items()
            ]
            fields.append(
                ("Changes", truncate_text("\n".join(diff_lines), EMBED_FIELD_LIMIT), False)
            )
    elif event_type in {"role_create", "role_delete", "role_update"}:
        name = details.get("name") or "role"
        role_id = details.get("role_id")
        id_note = f" (`{role_id}`)" if role_id else ""
        lines.append(f"Role **{name}**{id_note}.")
        changes = details.get("changes")
        if isinstance(changes, dict) and changes:
            diff_lines = [
                f"• **{k}**: `{v.get('before')}` → `{v.get('after')}`" for k, v in changes.items()
            ]
            fields.append(
                ("Changes", truncate_text("\n".join(diff_lines), EMBED_FIELD_LIMIT), False)
            )
    elif event_type == "voice_join":
        lines.append(
            f"{_user_ref(subject_user_id)} joined voice channel {_channel_ref(channel_id)}."
        )
    elif event_type == "voice_leave":
        lines.append(f"{_user_ref(subject_user_id)} left voice channel {_channel_ref(channel_id)}.")
    elif event_type == "voice_move":
        from_ch = _channel_ref(details.get("from_channel_id"))
        to_ch = _channel_ref(channel_id)
        lines.append(f"{_user_ref(subject_user_id)} moved from {from_ch} to {to_ch}.")
    else:
        lines.append(f"Event `{event_type}` recorded.")

    attachment = build_channel_mode_content_attachment(content_mode, event_type, content, details)
    description = truncate_text("\n".join(lines), EMBED_DESCRIPTION_LIMIT)
    return LogEmbedSpec(
        title=title,
        description=description,
        fields=tuple(fields),
        color_kind=_event_color_kind(event_type),
        footer=f"Category: {cat_spec.label}",
        attachment=attachment,
    )


def build_bot_action_embed_spec(
    row: AuditRow,
    style: CurrencyStyle | None = None,
) -> LogEmbedSpec:
    """Build a truncated, Discord-safe embed spec for a bot-action audit row."""
    resolved_style = style or DEFAULT_CURRENCY_STYLE
    line = format_audit_line(row, resolved_style)
    title = row.event_type.replace("_", " ").title()
    return LogEmbedSpec(
        title=title,
        description=truncate_text(line, EMBED_DESCRIPTION_LIMIT),
        color_kind=_event_color_kind(row.event_type, succeeded=row.succeeded),
        footer="Category: Bot actions",
    )


def _format_server_event_summary(
    entry: UnifiedAuditEntry,
    *,
    content_mode: MessageContentMode,
) -> str:
    et = entry.event_type
    d = entry.details
    subject = _user_ref(entry.subject_user_id, "unknown")
    actor = "unknown" if d.get("actor_unknown") else _user_ref(entry.actor_user_id, "System")
    ch = _channel_ref(entry.channel_id)

    if et == "member_join":
        return f"**Member join** · {subject}"
    if et == "member_leave":
        return f"**Member leave** · {subject}"
    if et == "member_nick_change":
        before = d.get("before") or "none"
        after = d.get("after") or "none"
        return f"**Nick change** · {subject} · `{before}` → `{after}`"
    if et == "member_roles_change":
        added = len(d.get("added_role_ids", ()))
        removed = len(d.get("removed_role_ids", ()))
        return f"**Roles change** · {subject} · +{added}/-{removed}"
    if et in {
        "member_ban",
        "member_unban",
        "member_kick",
        "member_timeout",
        "member_timeout_removed",
    }:
        label = et.replace("_", " ").title()
        reason = f" · {d['reason']}" if d.get("reason") else ""
        return f"**{label}** · {actor} → {subject}{reason}"
    if et in {"message_edit", "message_delete"}:
        label = "Message edited" if et == "message_edit" else "Message deleted"
        bot_tag = " [bot]" if d.get("is_bot") else ""
        base = f"**{label}** · {subject}{bot_tag} in {ch}"
        if content_mode is MessageContentMode.DATABASE and entry.content:
            if et == "message_edit":
                before = entry.content.get("before") or ""
                after = entry.content.get("after") or ""
                snippet = truncate_text(f"{before} → {after}", SEARCH_MESSAGE_PREVIEW_CHARS)
                return f"{base} · “{snippet}”"
            body = entry.content.get("content") or ""
            if body:
                snippet = truncate_text(str(body), SEARCH_MESSAGE_PREVIEW_CHARS)
                return f"{base} · “{snippet}”"
        return base
    if et == "message_bulk_delete":
        return f"**Bulk delete** · {d.get('count', 0)} messages in {ch}"
    if et in {"channel_create", "channel_delete", "channel_update"}:
        label = et.replace("_", " ").title()
        return f"**{label}** · #{d.get('name', 'channel')}"
    if et in {"role_create", "role_delete", "role_update"}:
        label = et.replace("_", " ").title()
        return f"**{label}** · {d.get('name', 'role')}"
    if et == "voice_join":
        return f"**Voice join** · {subject} → {ch}"
    if et == "voice_leave":
        return f"**Voice leave** · {subject} ← {ch}"
    if et == "voice_move":
        from_ch = _channel_ref(d.get("from_channel_id"))
        return f"**Voice move** · {subject} · {from_ch} → {ch}"

    label = et.replace("_", " ").title()
    return f"**{label}** · {actor} → {subject}"


def format_unified_audit_line(
    entry: UnifiedAuditEntry,
    style: CurrencyStyle | None = None,
    *,
    content_mode: MessageContentMode = MessageContentMode.DATABASE,
) -> str:
    """Render one row in `/audit search` with a Discord relative timestamp."""
    if entry.source == "bot_action":
        row = AuditRow(
            event_type=entry.event_type,
            succeeded=entry.succeeded,
            details=entry.details,
            created_at=entry.created_at,
            actor_user_id=entry.actor_user_id,
            subject_user_id=entry.subject_user_id,
        )
        return format_audit_line(row, style or DEFAULT_CURRENCY_STYLE)

    when = relative_timestamp(entry.created_at)
    body = _format_server_event_summary(entry, content_mode=content_mode)
    return f"{when} — {body}"
