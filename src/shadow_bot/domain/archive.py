"""Pure domain models, sanitization, turn grouping, and rendering for story archives.

Zero Discord or SQLAlchemy imports so slug/filename safety, OOC filtering,
turn merging, JSON serialization, Markdown story rendering, and manifest
README generation can be tested deterministically.
"""

from __future__ import annotations

import json
import posixpath
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlparse

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp"}
)

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_SLUG_DISALLOWED_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_OOC_PREFIX_RE = re.compile(r"^(?:\(ooc:|\[ooc:|ooc:)", re.IGNORECASE)
_EXCESS_BLANKS_RE = re.compile(r"\n{3,}")


@dataclass(frozen=True, slots=True)
class ArchivedAttachment:
    """Metadata and optional local download state for a message attachment."""

    id: int
    filename: str
    content_type: str | None
    size: int
    url: str
    local_path: str | None = None
    download_error: str | None = None
    description: str | None = None
    spoiler: bool = False
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True, slots=True)
class ArchivedEmbed:
    """Plain-data representation of a Discord embed."""

    title: str | None = None
    description: str | None = None
    url: str | None = None
    author_name: str | None = None
    footer_text: str | None = None
    image_url: str | None = None
    image_local_path: str | None = None
    thumbnail_url: str | None = None
    thumbnail_local_path: str | None = None
    fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ArchivedSticker:
    """Plain-data representation of a Discord sticker."""

    id: int
    name: str
    format_type: str
    url: str | None = None
    local_path: str | None = None


@dataclass(frozen=True, slots=True)
class ArchivedReaction:
    """Aggregated reaction count on an archived message."""

    emoji: str
    count: int


@dataclass(frozen=True, slots=True)
class ArchivedMessageSnapshot:
    """Plain-data representation of a forwarded message snapshot."""

    content: str
    created_at: datetime | None = None
    edited_at: datetime | None = None
    message_type: str = "default"
    flags: int = 0
    attachments: tuple[ArchivedAttachment, ...] = ()
    embeds: tuple[ArchivedEmbed, ...] = ()
    stickers: tuple[ArchivedSticker, ...] = ()


@dataclass(frozen=True, slots=True)
class ArchivedPollAnswer:
    """Plain-data representation of one answer option in a Discord poll."""

    id: int
    text: str | None = None
    emoji: str | None = None
    vote_count: int = 0
    victor: bool = False


@dataclass(frozen=True, slots=True)
class ArchivedPoll:
    """Plain-data representation of a Discord poll attached to a message."""

    question: str | None = None
    answers: tuple[ArchivedPollAnswer, ...] = ()
    multiple: bool = False
    expires_at: datetime | None = None
    total_votes: int = 0
    finalized: bool = False


@dataclass(frozen=True, slots=True)
class ArchivedMessage:
    """Full lossless representation of one archived Discord message."""

    id: int
    channel_id: int
    author_id: int
    author_name: str
    author_display_name: str
    author_is_bot: bool
    webhook_id: int | None
    created_at: datetime
    edited_at: datetime | None
    content: str
    pinned: bool = False
    message_type: str = "default"
    flags: int = 0
    reply_to_message_id: int | None = None
    reply_to_channel_id: int | None = None
    reply_to_guild_id: int | None = None
    attachments: tuple[ArchivedAttachment, ...] = ()
    embeds: tuple[ArchivedEmbed, ...] = ()
    stickers: tuple[ArchivedSticker, ...] = ()
    reactions: tuple[ArchivedReaction, ...] = ()
    snapshots: tuple[ArchivedMessageSnapshot, ...] = ()
    poll: ArchivedPoll | None = None


@dataclass(frozen=True, slots=True)
class ChannelArchiveRecord:
    """Summary metadata for a single archived channel or thread."""

    channel_id: int
    name: str
    kind: str
    category_id: int | None
    category_name: str | None
    parent_channel_id: int | None
    topic: str | None
    position: int
    archived: bool
    locked: bool
    message_count: int
    media_count: int
    media_failed_count: int
    json_relpath: str
    markdown_relpath: str


@dataclass(frozen=True, slots=True)
class SkippedChannel:
    """Record of a channel or thread that could not be archived."""

    channel_id: int
    name: str
    kind: str
    category_name: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class ArchiveManifest:
    """Top-level manifest describing a completed story archive run."""

    guild_id: int
    guild_name: str
    requested_by_user_id: int
    started_at: datetime
    completed_at: datetime
    scope: str
    merge_consecutive: bool
    download_media: bool
    include_threads: bool
    filter_ooc: bool
    channels: tuple[ChannelArchiveRecord, ...]
    skipped: tuple[SkippedChannel, ...]
    total_messages: int
    total_media_downloaded: int
    total_media_failed: int


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _to_utc(dt).isoformat()


def _fmt_utc_short(dt: datetime) -> str:
    return _to_utc(dt).strftime("%Y-%m-%d %H:%M UTC")


def _format_size(num_bytes: int) -> str:
    if num_bytes < 0:
        num_bytes = 0
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.1f} GB"


def _md_link_target(path: str) -> str:
    posix_path = path.replace("\\", "/")
    return quote(posix_path, safe="/")


def _md_external_url(url: str) -> str:
    stripped = url.strip()
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return _md_link_target(stripped)
    if parsed.scheme in {"http", "https"}:
        return stripped.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    return _md_link_target(stripped)


def _is_windows_reserved(name: str) -> bool:
    stem = name.split(".", 1)[0].upper()
    return stem in _WINDOWS_RESERVED_NAMES


def sanitize_slug(name: str, *, fallback: str = "item", max_length: int = 64) -> str:
    """Return a cross-platform safe path component derived from ``name``."""
    if max_length < 1:
        raise ValueError("max_length must be at least 1")

    normalized = unicodedata.normalize("NFKD", name or "")
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = _SLUG_DISALLOWED_RE.sub("-", ascii_text.strip())
    cleaned = _MULTI_DASH_RE.sub("-", cleaned).strip(".-")

    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback.strip(".-") or "item"

    if _is_windows_reserved(cleaned):
        cleaned = f"_{cleaned}"

    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(".-")

    if not cleaned or cleaned in {".", ".."}:
        cleaned = (fallback.strip(".-") or "item")[:max_length]

    if _is_windows_reserved(cleaned):
        prefix = "_"
        cleaned = f"{prefix}{cleaned}"[:max_length]

    return cleaned


def safe_media_filename(
    message_id: int,
    index: int,
    original_filename: str,
    *,
    max_length: int = 120,
) -> str:
    """Build a traversal-proof local filename ``{message_id}_{index}_{stem}{ext}``."""
    raw = (original_filename or "").replace("\\", "/")
    base = posixpath.basename(raw).strip()

    dot_pos = base.rfind(".")
    if dot_pos > 0:
        stem_raw = base[:dot_pos]
        ext_candidate = base[dot_pos:].lower()
        ext = ext_candidate if _SAFE_EXT_RE.match(ext_candidate) else ""
    else:
        stem_raw = base
        ext = ""

    prefix = f"{message_id}_{index}_"
    available_for_stem = max(1, max_length - len(prefix) - len(ext))
    stem = sanitize_slug(stem_raw, fallback="file", max_length=available_for_stem)
    result = f"{prefix}{stem}{ext}"
    if len(result) > max_length:
        result = result[:max_length].rstrip(".-")
    return result


def is_image_filename(filename: str, content_type: str | None = None) -> bool:
    """Return True if a file looks like an image by content type or extension."""
    if content_type and content_type.strip().lower().startswith("image/"):
        return True
    lower = (filename or "").strip().lower()
    dot_pos = lower.rfind(".")
    if dot_pos == -1:
        return False
    return lower[dot_pos:] in IMAGE_EXTENSIONS


def speaker_label(msg: ArchivedMessage) -> str:
    """Human-readable speaker name for a message."""
    return msg.author_display_name.strip() or msg.author_name.strip() or f"User {msg.author_id}"


def speaker_key(msg: ArchivedMessage) -> tuple[int, str, int | None]:
    """Identity key preventing Tupperbox/PluralKit characters on one webhook from merging."""
    return (msg.author_id, speaker_label(msg), msg.webhook_id)


def is_ooc_line(line: str) -> bool:
    """Return True for standalone RP out-of-character lines."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith("((") and (stripped.endswith("))") or stripped.endswith(")")):
        return True
    if stripped.startswith("[[") and stripped.endswith("]]"):
        return True
    if stripped.startswith("//"):
        return True
    return bool(_OOC_PREFIX_RE.match(stripped))


def strip_ooc_content(text: str) -> str:
    """Remove standalone OOC lines while preserving narrative lines and spacing."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    kept = [line for line in normalized.split("\n") if not is_ooc_line(line)]
    joined = "\n".join(kept)
    joined = _EXCESS_BLANKS_RE.sub("\n\n", joined)
    return joined.strip()


def group_story_turns(
    messages: Sequence[ArchivedMessage],
    *,
    merge_consecutive: bool = True,
    max_gap_minutes: int = 30,
) -> list[list[ArchivedMessage]]:
    """Group chronological messages into readable story turns."""
    if not messages:
        return []
    if not merge_consecutive:
        return [[msg] for msg in messages]

    max_gap = timedelta(minutes=max_gap_minutes)
    turns: list[list[ArchivedMessage]] = [[messages[0]]]

    for msg in messages[1:]:
        current_turn = turns[-1]
        prev = current_turn[-1]
        gap = _to_utc(msg.created_at) - _to_utc(prev.created_at)

        same_speaker = speaker_key(msg) == speaker_key(prev)
        both_default = msg.message_type == "default" and prev.message_type == "default"
        reply_ok = msg.reply_to_message_id is None or msg.reply_to_message_id == prev.id
        within_gap = timedelta(0) <= gap <= max_gap

        if same_speaker and both_default and reply_ok and within_gap:
            current_turn.append(msg)
        else:
            turns.append([msg])

    return turns


def _join_media_rel(media_rel_prefix: str, local_path: str) -> str:
    prefix = media_rel_prefix.rstrip("/\\")
    rel = local_path.lstrip("/\\")
    return f"{prefix}/{rel}" if prefix else rel


def _render_attachment(att: ArchivedAttachment, media_rel_prefix: str) -> str:
    if att.local_path:
        rel_path = _join_media_rel(media_rel_prefix, att.local_path)
        target = _md_link_target(rel_path)
        if is_image_filename(att.filename, att.content_type):
            return f"![{att.filename}]({target})"
        return f"[Attachment: {att.filename} ({_format_size(att.size)})]({target})"
    if att.download_error:
        size_label = _format_size(att.size)
        return f"*[Attachment unavailable: {att.filename} ({size_label}) — {att.download_error}]*"
    return f"*[Attachment: {att.filename} ({_format_size(att.size)}) — not downloaded]*"


def _render_embed(embed: ArchivedEmbed, media_rel_prefix: str) -> list[str]:
    lines: list[str] = []
    if embed.author_name:
        lines.append(f"> **{embed.author_name}**")
    if embed.title:
        if embed.url:
            lines.append(f"> **[{embed.title}]({_md_external_url(embed.url)})**")
        else:
            lines.append(f"> **{embed.title}**")
    if embed.description:
        for desc_line in embed.description.replace("\r\n", "\n").split("\n"):
            lines.append(f"> {desc_line}" if desc_line else ">")
    for field_name, field_value in embed.fields:
        lines.append(f"> **{field_name}:** {field_value}")
    if embed.image_local_path:
        rel = _join_media_rel(media_rel_prefix, embed.image_local_path)
        lines.append(f"> ![Embed image]({_md_link_target(rel)})")
    if embed.thumbnail_local_path:
        rel = _join_media_rel(media_rel_prefix, embed.thumbnail_local_path)
        lines.append(f"> ![Embed thumbnail]({_md_link_target(rel)})")
    if embed.footer_text:
        lines.append(f"> *{embed.footer_text}*")
    return lines


def _render_sticker(sticker: ArchivedSticker, media_rel_prefix: str) -> str:
    if sticker.local_path:
        rel = _join_media_rel(media_rel_prefix, sticker.local_path)
        return f"![Sticker: {sticker.name}]({_md_link_target(rel)})"
    return f"*[Sticker: {sticker.name}]*"


def _render_snapshot(
    snap: ArchivedMessageSnapshot,
    *,
    filter_ooc: bool,
    media_rel_prefix: str,
) -> list[str]:
    lines: list[str] = []
    if snap.created_at is not None:
        lines.append(f"> **Forwarded message** *({_fmt_utc_short(snap.created_at)}):*")
    else:
        lines.append("> **Forwarded message:**")
    snap_content = strip_ooc_content(snap.content) if filter_ooc else snap.content.strip()
    if snap_content:
        for content_line in snap_content.replace("\r\n", "\n").split("\n"):
            lines.append(f"> {content_line}" if content_line else ">")
    for att in snap.attachments:
        lines.append(f"> {_render_attachment(att, media_rel_prefix)}")
    for embed in snap.embeds:
        for emb_line in _render_embed(embed, media_rel_prefix):
            lines.append(f"> {emb_line}")
    for sticker in snap.stickers:
        lines.append(f"> {_render_sticker(sticker, media_rel_prefix)}")
    return lines


def _render_poll(poll: ArchivedPoll) -> list[str]:
    question = poll.question.strip() if poll.question else "Poll"
    meta_parts: list[str] = []
    if poll.finalized:
        meta_parts.append("Finalized")
    if poll.multiple:
        meta_parts.append("Multiple choice")
    vote_label = "vote" if poll.total_votes == 1 else "votes"
    meta_parts.append(f"{poll.total_votes} {vote_label}")
    if poll.expires_at is not None:
        meta_parts.append(f"expires {_fmt_utc_short(poll.expires_at)}")
    lines: list[str] = [f"> **Poll:** {question} *({', '.join(meta_parts)})*"]
    for answer in poll.answers:
        label_parts: list[str] = []
        if answer.emoji:
            label_parts.append(answer.emoji)
        if answer.text:
            label_parts.append(answer.text)
        label = " ".join(label_parts) if label_parts else f"Option {answer.id}"
        ans_vote_label = "vote" if answer.vote_count == 1 else "votes"
        winner = " (winner)" if answer.victor else ""
        lines.append(f"> - {label}: {answer.vote_count} {ans_vote_label}{winner}")
    return lines


def _snippet(text: str, limit: int = 80) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 1].rstrip() + "…"


def render_story_markdown(
    channel_name: str,
    *,
    guild_name: str,
    category_name: str | None,
    topic: str | None,
    messages: Sequence[ArchivedMessage],
    merge_consecutive: bool = True,
    filter_ooc: bool = False,
    media_rel_prefix: str = "../media",
) -> str:
    """Render a clean, readable Markdown story document for one channel."""
    lines: list[str] = [f"# {channel_name}", ""]
    lines.append(f"- **Server:** {guild_name}")
    if category_name:
        lines.append(f"- **Category:** {category_name}")
    if topic:
        lines.append(f"- **Topic:** {topic}")
    lines.append(f"- **Messages:** {len(messages)}")
    if messages:
        first_ts = _fmt_utc_short(messages[0].created_at)
        last_ts = _fmt_utc_short(messages[-1].created_at)
        date_range = first_ts if first_ts == last_ts else f"{first_ts} – {last_ts}"
        lines.append(f"- **Date range:** {date_range}")
    lines.extend(["", "---", ""])

    if not messages:
        lines.append("*No messages in this channel.*")
        lines.append("")
        return "\n".join(lines)

    by_id: dict[int, ArchivedMessage] = {msg.id: msg for msg in messages}
    turns = group_story_turns(messages, merge_consecutive=merge_consecutive)

    for turn in turns:
        paragraphs: list[str] = []
        has_rich_content = False

        for msg in turn:
            content = strip_ooc_content(msg.content) if filter_ooc else msg.content.strip()
            if content:
                paragraphs.append(content)
            if (
                msg.attachments
                or msg.embeds
                or msg.stickers
                or msg.snapshots
                or msg.poll is not None
            ):
                has_rich_content = True

        if filter_ooc and not paragraphs and not has_rich_content:
            continue

        first = turn[0]
        pin_mark = " 📌" if any(m.pinned for m in turn) else ""
        header = f"### {speaker_label(first)} *({_fmt_utc_short(first.created_at)})*{pin_mark}"
        lines.append(header)

        if first.reply_to_message_id is not None and not first.snapshots:
            replied = by_id.get(first.reply_to_message_id)
            if replied is not None:
                replied_content = (
                    strip_ooc_content(replied.content) if filter_ooc else replied.content.strip()
                )
                if replied_content:
                    ref_text = _snippet(replied_content)
                    lines.append(f'> *Replying to {speaker_label(replied)}: "{ref_text}"*')
                elif (
                    replied.attachments
                    or replied.embeds
                    or replied.stickers
                    or replied.snapshots
                    or replied.poll is not None
                ):
                    lines.append(f'> *Replying to {speaker_label(replied)}: "(attachment/embed)"*')
                else:
                    lines.append(f"> *Replying to {speaker_label(replied)}*")
            else:
                lines.append(f"> *Replying to message {first.reply_to_message_id}*")

        lines.append("")

        for paragraph in paragraphs:
            lines.append(paragraph)
            lines.append("")

        for msg in turn:
            for att in msg.attachments:
                lines.append(_render_attachment(att, media_rel_prefix))
                lines.append("")
            for embed in msg.embeds:
                embed_lines = _render_embed(embed, media_rel_prefix)
                if embed_lines:
                    lines.extend(embed_lines)
                    lines.append("")
            for sticker in msg.stickers:
                lines.append(_render_sticker(sticker, media_rel_prefix))
                lines.append("")
            for snap in msg.snapshots:
                snap_lines = _render_snapshot(
                    snap,
                    filter_ooc=filter_ooc,
                    media_rel_prefix=media_rel_prefix,
                )
                if snap_lines:
                    lines.extend(snap_lines)
                    lines.append("")
            if msg.poll is not None:
                poll_lines = _render_poll(msg.poll)
                if poll_lines:
                    lines.extend(poll_lines)
                    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _attachment_to_dict(att: ArchivedAttachment) -> dict[str, Any]:
    return {
        "id": att.id,
        "filename": att.filename,
        "content_type": att.content_type,
        "size": att.size,
        "url": att.url,
        "local_path": att.local_path,
        "download_error": att.download_error,
        "description": att.description,
        "spoiler": att.spoiler,
        "width": att.width,
        "height": att.height,
    }


def _embed_to_dict(emb: ArchivedEmbed) -> dict[str, Any]:
    return {
        "title": emb.title,
        "description": emb.description,
        "url": emb.url,
        "author_name": emb.author_name,
        "footer_text": emb.footer_text,
        "image_url": emb.image_url,
        "image_local_path": emb.image_local_path,
        "thumbnail_url": emb.thumbnail_url,
        "thumbnail_local_path": emb.thumbnail_local_path,
        "fields": [{"name": name, "value": value} for name, value in emb.fields],
    }


def _sticker_to_dict(stk: ArchivedSticker) -> dict[str, Any]:
    return {
        "id": stk.id,
        "name": stk.name,
        "format_type": stk.format_type,
        "url": stk.url,
        "local_path": stk.local_path,
    }


def _snapshot_to_dict(snap: ArchivedMessageSnapshot) -> dict[str, Any]:
    return {
        "content": snap.content,
        "created_at": _iso_utc(snap.created_at),
        "edited_at": _iso_utc(snap.edited_at),
        "message_type": snap.message_type,
        "flags": snap.flags,
        "attachments": [_attachment_to_dict(att) for att in snap.attachments],
        "embeds": [_embed_to_dict(emb) for emb in snap.embeds],
        "stickers": [_sticker_to_dict(stk) for stk in snap.stickers],
    }


def _poll_to_dict(poll: ArchivedPoll) -> dict[str, Any]:
    return {
        "question": poll.question,
        "multiple": poll.multiple,
        "expires_at": _iso_utc(poll.expires_at),
        "total_votes": poll.total_votes,
        "finalized": poll.finalized,
        "answers": [
            {
                "id": ans.id,
                "text": ans.text,
                "emoji": ans.emoji,
                "vote_count": ans.vote_count,
                "victor": ans.victor,
            }
            for ans in poll.answers
        ],
    }


def _message_to_dict(msg: ArchivedMessage) -> dict[str, Any]:
    return {
        "id": msg.id,
        "channel_id": msg.channel_id,
        "author_id": msg.author_id,
        "author_name": msg.author_name,
        "author_display_name": msg.author_display_name,
        "author_is_bot": msg.author_is_bot,
        "webhook_id": msg.webhook_id,
        "created_at": _iso_utc(msg.created_at),
        "edited_at": _iso_utc(msg.edited_at),
        "content": msg.content,
        "pinned": msg.pinned,
        "message_type": msg.message_type,
        "flags": msg.flags,
        "reply_to_message_id": msg.reply_to_message_id,
        "reply_to_channel_id": msg.reply_to_channel_id,
        "reply_to_guild_id": msg.reply_to_guild_id,
        "attachments": [_attachment_to_dict(att) for att in msg.attachments],
        "embeds": [_embed_to_dict(emb) for emb in msg.embeds],
        "stickers": [_sticker_to_dict(stk) for stk in msg.stickers],
        "reactions": [{"emoji": rx.emoji, "count": rx.count} for rx in msg.reactions],
        "message_snapshots": [_snapshot_to_dict(snap) for snap in msg.snapshots],
        "poll": _poll_to_dict(msg.poll) if msg.poll is not None else None,
    }


def serialize_channel_json(
    channel_meta: dict[str, Any],
    messages: Sequence[ArchivedMessage],
) -> str:
    """Serialize one channel's metadata and messages as lossless UTF-8 JSON."""
    payload = {
        "channel": channel_meta,
        "message_count": len(messages),
        "messages": [_message_to_dict(msg) for msg in messages],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def serialize_manifest_json(manifest: ArchiveManifest) -> str:
    """Serialize an ``ArchiveManifest`` as lossless UTF-8 JSON."""
    payload = {
        "guild_id": manifest.guild_id,
        "guild_name": manifest.guild_name,
        "requested_by_user_id": manifest.requested_by_user_id,
        "started_at": _iso_utc(manifest.started_at),
        "completed_at": _iso_utc(manifest.completed_at),
        "scope": manifest.scope,
        "merge_consecutive": manifest.merge_consecutive,
        "download_media": manifest.download_media,
        "include_threads": manifest.include_threads,
        "filter_ooc": manifest.filter_ooc,
        "total_messages": manifest.total_messages,
        "total_media_downloaded": manifest.total_media_downloaded,
        "total_media_failed": manifest.total_media_failed,
        "channels": [
            {
                "channel_id": ch.channel_id,
                "name": ch.name,
                "kind": ch.kind,
                "category_id": ch.category_id,
                "category_name": ch.category_name,
                "parent_channel_id": ch.parent_channel_id,
                "topic": ch.topic,
                "position": ch.position,
                "archived": ch.archived,
                "locked": ch.locked,
                "message_count": ch.message_count,
                "media_count": ch.media_count,
                "media_failed_count": ch.media_failed_count,
                "json_relpath": ch.json_relpath,
                "markdown_relpath": ch.markdown_relpath,
            }
            for ch in manifest.channels
        ],
        "skipped": [
            {
                "channel_id": sk.channel_id,
                "name": sk.name,
                "kind": sk.kind,
                "category_name": sk.category_name,
                "reason": sk.reason,
            }
            for sk in manifest.skipped
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def render_archive_readme(manifest: ArchiveManifest) -> str:
    """Render the top-level ``README.md`` table of contents and audit summary."""
    lines: list[str] = [f"# Story Archive: {manifest.guild_name}", ""]
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- **Guild ID:** `{manifest.guild_id}`")
    lines.append(f"- **Requested by user ID:** `{manifest.requested_by_user_id}`")
    lines.append(f"- **Started:** {_fmt_utc_short(manifest.started_at)}")
    lines.append(f"- **Completed:** {_fmt_utc_short(manifest.completed_at)}")
    lines.append(f"- **Scope:** `{manifest.scope}`")
    lines.append(
        "- **Options:** "
        f"merge_consecutive=`{manifest.merge_consecutive}`, "
        f"download_media=`{manifest.download_media}`, "
        f"include_threads=`{manifest.include_threads}`, "
        f"filter_ooc=`{manifest.filter_ooc}`"
    )
    lines.append(f"- **Archived channels/threads:** {len(manifest.channels)}")
    lines.append(f"- **Skipped channels/threads:** {len(manifest.skipped)}")
    lines.append(f"- **Total messages:** {manifest.total_messages}")
    lines.append(f"- **Media downloaded:** {manifest.total_media_downloaded}")
    lines.append(f"- **Media failed:** {manifest.total_media_failed}")
    lines.append("")

    lines.append("## Table of Contents")
    lines.append("")
    if not manifest.channels:
        lines.append("*No channels were archived.*")
        lines.append("")
    else:
        grouped: dict[str, list[ChannelArchiveRecord]] = defaultdict(list)
        for ch in manifest.channels:
            grouped[ch.category_name or "Uncategorized"].append(ch)

        for cat_name in sorted(grouped):
            lines.append(f"### {cat_name}")
            lines.append("")
            ordered_channels = sorted(
                grouped[cat_name],
                key=lambda item: (item.position, item.name.lower()),
            )
            for ch in ordered_channels:
                md_link = _md_link_target(ch.markdown_relpath)
                json_link = _md_link_target(ch.json_relpath)
                media_note = f", {ch.media_count} media" if ch.media_count else ""
                fail_note = (
                    f", {ch.media_failed_count} failed media" if ch.media_failed_count else ""
                )
                lines.append(
                    f"- **{ch.name}** (`{ch.kind}`) — "
                    f"[Story]({md_link}) | [JSON]({json_link}) "
                    f"({ch.message_count} messages{media_note}{fail_note})"
                )
            lines.append("")

    lines.append("## Audit: Skipped Channels & Media Failures")
    lines.append("")
    if not manifest.skipped:
        lines.append("- **Skipped channels:** None")
    else:
        lines.append("### Skipped Channels")
        lines.append("")
        for sk in manifest.skipped:
            cat_info = f" ({sk.category_name})" if sk.category_name else ""
            lines.append(f"- `{sk.channel_id}` **{sk.name}**{cat_info} [`{sk.kind}`]: {sk.reason}")
        lines.append("")

    failed_channels = [ch for ch in manifest.channels if ch.media_failed_count > 0]
    if not failed_channels and manifest.total_media_failed == 0:
        lines.append("- **Media failures:** None")
    else:
        lines.append("")
        lines.append("### Channels With Failed Media Downloads")
        lines.append("")
        for ch in failed_channels:
            json_link = _md_link_target(ch.json_relpath)
            lines.append(
                f"- **{ch.name}** (`{ch.channel_id}`): "
                f"{ch.media_failed_count} failed — see [JSON]({json_link})"
            )

    lines.append("")
    return "\n".join(lines)
