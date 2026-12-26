"""Service layer for private, owner-only Discord story and server archival.

Exports lossless raw JSON, clean Markdown story transcripts, downloaded
Discord CDN media (with strict SSRF and size-cap protections), a JSON
manifest, and a top-level README table of contents.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import tempfile
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp
import discord

from shadow_bot.domain.archive import (
    ArchivedAttachment,
    ArchivedEmbed,
    ArchivedMessage,
    ArchivedMessageSnapshot,
    ArchivedPoll,
    ArchivedPollAnswer,
    ArchivedReaction,
    ArchivedSticker,
    ArchiveManifest,
    ChannelArchiveRecord,
    SkippedChannel,
    render_archive_readme,
    render_story_markdown,
    safe_media_filename,
    sanitize_slug,
    serialize_channel_json,
    serialize_manifest_json,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

HISTORY_FETCH_TIMEOUT_SECONDS = 30.0
MEDIA_DOWNLOAD_TOTAL_TIMEOUT_SECONDS = 300.0
MEDIA_SOCK_CONNECT_TIMEOUT_SECONDS = 15.0
MEDIA_SOCK_READ_TIMEOUT_SECONDS = 30.0
MEDIA_DOWNLOAD_TIMEOUT_SECONDS = MEDIA_DOWNLOAD_TOTAL_TIMEOUT_SECONDS
MAX_MEDIA_BYTES = 100 * 1024 * 1024
MEDIA_CHUNK_SIZE = 65536
MEDIA_WRITE_BUFFER_BYTES = 512 * 1024
MEDIA_DOWNLOAD_CONCURRENCY = 6
DEFAULT_ARCHIVE_DIR = Path("/var/lib/shadow-bot/archives")
ALLOWED_DISCORD_MEDIA_HOSTS: frozenset[str] = frozenset(
    {"cdn.discordapp.com", "media.discordapp.net"}
)

ArchivableChannel = discord.TextChannel | discord.Thread | discord.ForumChannel
ProgressCallback = Callable[["ArchiveProgress"], Awaitable[None]]


class ArchiveAlreadyRunningError(RuntimeError):
    """Raised when an archive job is already active for the given guild."""


class ArchiveConfigurationError(RuntimeError):
    """Raised when archival cannot run due to missing or invalid configuration."""


@dataclass(frozen=True, slots=True)
class ArchiveProgress:
    """Snapshot reported to progress callbacks during an archive run."""

    channels_done: int
    channels_total: int
    current_channel: str
    messages_archived: int
    media_downloaded: int
    media_failed: int


@dataclass(frozen=True, slots=True)
class ArchiveRunResult:
    """Outputs produced by a completed archive run."""

    manifest: ArchiveManifest
    output_dir: Path
    readme_path: Path
    manifest_path: Path


@dataclass(frozen=True, slots=True)
class ArchiveReadiness:
    """Diagnostic status returned by ``/archive status``."""

    message_content_enabled: bool
    output_dir: Path
    output_dir_writable: bool
    output_dir_error: str | None
    archive_running: bool
    readable_channels: int
    inaccessible_channels: tuple[str, ...]
    missing_manage_threads_channels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SavedArchiveSummary:
    """Lightweight summary loaded from a saved archive's ``manifest.json``."""

    guild_id: int
    guild_name: str
    scope: str
    completed_at: str
    channel_count: int
    skipped_count: int
    total_messages: int
    total_media_downloaded: int
    total_media_failed: int
    archive_dir: Path


@dataclass(frozen=True, slots=True)
class _MediaDownloadJob:
    """Queued media download targeting a pre-allocated path inside a channel."""

    url: str
    target_path: Path
    rel_path: str
    key: tuple[int, str, int]


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_allowed_media_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.username is None
        and parsed.password is None
        and parsed.hostname is not None
        and parsed.hostname.lower() in ALLOWED_DISCORD_MEDIA_HOSTS
        and port in (None, 443)
    )


def _safe_url_path(url: str) -> str:
    try:
        return urlparse(url).path
    except ValueError:
        return ""


def _channel_kind(channel: ArchivableChannel) -> str:
    if isinstance(channel, discord.ForumChannel):
        return "forum"
    if isinstance(channel, discord.Thread):
        return "thread"
    is_news = getattr(channel, "is_news", None)
    if callable(is_news) and is_news():
        return "announcement"
    return "text"


def _channel_category(
    channel: ArchivableChannel,
) -> tuple[int | None, str | None]:
    if isinstance(channel, discord.Thread):
        parent = channel.parent
        category = parent.category if parent is not None else None
    else:
        category = channel.category
    if category is None:
        return (None, None)
    return (category.id, category.name)


def _probe_writable_dir(root: Path) -> tuple[bool, str | None]:
    try:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".archive_probe_", dir=root, delete=True
        ) as handle:
            handle.write(b"ok")
            handle.flush()
        return (True, None)
    except OSError as exc:
        return (False, str(exc))


_HAS_POSIX_DIR_FD = (
    os.name != "nt"
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
)


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _strip_win_extended_prefix(path: Path) -> Path:
    if os.name != "nt":
        return path
    raw = str(path)
    if raw.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + raw[8:])
    if raw.startswith("\\\\?\\"):
        return Path(raw[4:])
    return path


def _validate_contained_relpath(
    target: Path,
    root_resolved: Path,
    label: str = "archive directory",
) -> Path:
    root_resolved = _strip_win_extended_prefix(root_resolved)
    root_norm = Path(os.path.normpath(str(root_resolved)))
    target_norm = Path(
        os.path.normpath(
            str(
                _strip_win_extended_prefix(target)
                if target.is_absolute()
                else _strip_win_extended_prefix(target.resolve())
            )
        )
    )
    try:
        rel = target_norm.relative_to(root_norm)
    except ValueError as exc:
        raise ArchiveConfigurationError(f"Resolved path escapes {label}: {target}") from exc

    cur = root_norm
    for part in rel.parts:
        if part in {".", ".."} or "/" in part or "\\" in part:
            raise ArchiveConfigurationError(f"Resolved path escapes {label}: {target}")
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ArchiveConfigurationError(f"Resolved path escapes {label}: {cur}")
        if cur.exists():
            try:
                _strip_win_extended_prefix(cur.resolve()).relative_to(root_resolved)
            except ValueError as exc:
                raise ArchiveConfigurationError(f"Resolved path escapes {label}: {cur}") from exc

    target_resolved = _strip_win_extended_prefix(target.resolve())
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ArchiveConfigurationError(f"Resolved path escapes {label}: {target}") from exc
    return rel


def _assert_within_root(target: Path, root: Path, label: str = "archive directory") -> Path:
    root_resolved = root.resolve()
    _validate_contained_relpath(target, root_resolved, label)
    return target.resolve()


def _open_parent_dir_fd_posix(
    root_resolved: Path,
    rel_parts: tuple[str, ...],
    *,
    create: bool,
    label: str = "archive directory",
) -> int:
    try:
        cur_fd = os.open(
            root_resolved,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ArchiveConfigurationError(
                f"Resolved path escapes {label}: {root_resolved}"
            ) from exc
        raise
    try:
        for part in rel_parts:
            if not part or part in {".", ".."} or "/" in part or "\\" in part:
                raise ArchiveConfigurationError(f"Resolved path escapes {label}: {part}")
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, mode=0o750, dir_fd=cur_fd)
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=cur_fd,
                )
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise ArchiveConfigurationError(
                        f"Resolved path escapes {label}: {part}"
                    ) from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(cur_fd)
        raise


def _open_file_contained(
    target: Path,
    root_resolved: Path,
    *,
    label: str = "archive directory",
) -> Any:
    rel = _validate_contained_relpath(target, root_resolved, label)
    if not rel.parts:
        raise ArchiveConfigurationError(f"Resolved path escapes {label}: {target}")
    parent_parts = rel.parts[:-1]
    filename = rel.parts[-1]
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
        raise ArchiveConfigurationError(f"Resolved path escapes {label}: {target}")

    if _HAS_POSIX_DIR_FD:
        parent_fd = _open_parent_dir_fd_posix(
            root_resolved,
            parent_parts,
            create=True,
            label=label,
        )
        try:
            try:
                file_fd = os.open(
                    filename,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o640,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ArchiveConfigurationError(
                        f"Resolved path escapes {label}: {target}"
                    ) from exc
                raise
        finally:
            with contextlib.suppress(OSError):
                os.close(parent_fd)
        try:
            return os.fdopen(file_fd, "wb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(file_fd)
            raise

    _validate_contained_relpath(target, root_resolved, label)
    return _ensure_parent_and_open(target)


def _allocate_run_dir(
    root: Path,
    guild_name: str,
    guild_id: int,
    started_at: datetime,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    root_resolved = root.resolve()
    guild_dir_name = f"{sanitize_slug(guild_name, fallback='server')}_{guild_id}"
    guild_dir = root_resolved / guild_dir_name
    _assert_within_root(guild_dir, root_resolved, "archive root")
    stamp = _to_utc(started_at).strftime("%Y%m%d_%H%M%SZ")
    candidate = guild_dir / stamp
    suffix = 1
    while candidate.exists():
        candidate = guild_dir / f"{stamp}_{suffix}"
        suffix += 1
    _assert_within_root(candidate, root_resolved, "archive root")
    if _HAS_POSIX_DIR_FD:
        guild_fd = _open_parent_dir_fd_posix(
            root_resolved,
            (guild_dir_name,),
            create=True,
            label="archive root",
        )
        try:
            os.mkdir(candidate.name, mode=0o750, dir_fd=guild_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(guild_fd)
    else:
        _validate_contained_relpath(candidate, root_resolved, "archive root")
        candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _write_text_atomic(path: Path, content: str, *, root: Path | None = None) -> None:
    data = content.encode("utf-8")
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    if root is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(data)
        tmp_path.replace(path)
        return

    root_resolved = root.resolve()
    rel = _validate_contained_relpath(path, root_resolved, "archive directory")
    if not rel.parts:
        raise ArchiveConfigurationError(f"Resolved path escapes archive directory: {path}")
    tmp_name = tmp_path.name
    final_name = rel.parts[-1]

    if _HAS_POSIX_DIR_FD:
        parent_fd = _open_parent_dir_fd_posix(
            root_resolved,
            rel.parts[:-1],
            create=True,
            label="archive directory",
        )
        try:
            try:
                file_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o640,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ArchiveConfigurationError(
                        f"Resolved path escapes archive directory: {tmp_path}"
                    ) from exc
                raise
            try:
                with os.fdopen(file_fd, "wb") as handle:
                    handle.write(data)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
                raise
            try:
                os.replace(tmp_name, final_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except (NotImplementedError, TypeError):
                tmp_path.replace(path)
        finally:
            with contextlib.suppress(OSError):
                os.close(parent_fd)
        return

    _validate_contained_relpath(path, root_resolved, "archive directory")
    _validate_contained_relpath(tmp_path, root_resolved, "archive directory")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path.write_bytes(data)
    _validate_contained_relpath(path, root_resolved, "archive directory")
    tmp_path.replace(path)


def _write_manifest_and_readme(
    manifest: ArchiveManifest,
    manifest_path: Path,
    readme_path: Path,
    root: Path,
) -> None:
    _write_text_atomic(manifest_path, serialize_manifest_json(manifest), root=root)
    _write_text_atomic(readme_path, render_archive_readme(manifest), root=root)


def _write_channel_outputs(
    output_dir: Path,
    json_relpath: str,
    markdown_relpath: str,
    channel_meta: dict[str, Any],
    archived_messages: list[ArchivedMessage],
    *,
    output_root: Path | None = None,
    channel_name: str,
    guild_name: str,
    category_name: str | None,
    topic: str | None,
    merge_consecutive: bool,
    filter_ooc: bool,
    media_rel_prefix: str,
) -> None:
    json_text = serialize_channel_json(channel_meta, archived_messages)
    md_text = render_story_markdown(
        channel_name,
        guild_name=guild_name,
        category_name=category_name,
        topic=topic,
        messages=archived_messages,
        merge_consecutive=merge_consecutive,
        filter_ooc=filter_ooc,
        media_rel_prefix=media_rel_prefix,
    )
    boundary = output_root if output_root is not None else output_dir
    _write_text_atomic(output_dir / json_relpath, json_text, root=boundary)
    _write_text_atomic(output_dir / markdown_relpath, md_text, root=boundary)


def _scan_saved_archives(root: Path) -> list[SavedArchiveSummary]:
    if not root.exists() or not root.is_dir():
        return []

    summaries: list[SavedArchiveSummary] = []
    for manifest_path in root.glob("*/*/manifest.json"):
        try:
            raw = manifest_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue
            channels = data.get("channels")
            skipped = data.get("skipped")
            summaries.append(
                SavedArchiveSummary(
                    guild_id=int(data["guild_id"]),
                    guild_name=str(data["guild_name"]),
                    scope=str(data["scope"]),
                    completed_at=str(data["completed_at"]),
                    channel_count=len(channels) if isinstance(channels, list) else 0,
                    skipped_count=len(skipped) if isinstance(skipped, list) else 0,
                    total_messages=int(data.get("total_messages", 0)),
                    total_media_downloaded=int(data.get("total_media_downloaded", 0)),
                    total_media_failed=int(data.get("total_media_failed", 0)),
                    archive_dir=manifest_path.parent,
                )
            )
        except (OSError, ValueError, KeyError, TypeError):
            LOGGER.warning("Skipping unreadable archive manifest: %s", manifest_path)
            continue

    summaries.sort(key=lambda item: item.completed_at, reverse=True)
    return summaries


def _ensure_parent_and_open(path: Path) -> Any:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("wb")


def _safe_unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _safe_unlink_contained(path: Path, root: Path) -> None:
    root_resolved = root.resolve()
    try:
        rel = _validate_contained_relpath(path, root_resolved, "archive media directory")
    except (ArchiveConfigurationError, OSError):
        return
    if not rel.parts:
        return

    if _HAS_POSIX_DIR_FD:
        parent_fd: int | None = None
        try:
            parent_fd = _open_parent_dir_fd_posix(
                root_resolved,
                rel.parts[:-1],
                create=False,
                label="archive media directory",
            )
            with contextlib.suppress(OSError):
                os.unlink(rel.name, dir_fd=parent_fd)
        except (FileNotFoundError, ArchiveConfigurationError, OSError):
            return
        finally:
            if parent_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(parent_fd)
        return

    try:
        _validate_contained_relpath(path, root_resolved, "archive media directory")
    except (ArchiveConfigurationError, OSError):
        return
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _prepare_channel_media_dir(
    output_root: Path,
    media_root: Path,
    channel_media_dir: Path,
) -> tuple[Path, Path | None, str | None, set[str]]:
    """Pre-resolve the containment boundary and scan existing channel filenames once."""
    boundary_resolved = output_root.resolve()
    try:
        _validate_contained_relpath(media_root, boundary_resolved, "media directory")
        _validate_contained_relpath(channel_media_dir, boundary_resolved, "media directory")
    except ArchiveConfigurationError as exc:
        return (boundary_resolved, None, str(exc), set())

    used_filenames: set[str] = set()
    if channel_media_dir.exists() and channel_media_dir.is_dir():
        try:
            with os.scandir(channel_media_dir) as entries:
                for entry in entries:
                    used_filenames.add(entry.name)
        except OSError:
            pass
    return (boundary_resolved, channel_media_dir, None, used_filenames)


class ArchiveService:
    """Orchestrates Discord channel/thread archival into local disk bundles."""

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot
        self._active_guilds: set[int] = set()
        self._state_lock = asyncio.Lock()

    def output_root(self) -> Path:
        return self.bot.settings.archive_output_dir or DEFAULT_ARCHIVE_DIR

    def is_running(self, guild_id: int) -> bool:
        return guild_id in self._active_guilds

    def is_message_content_enabled(self) -> bool:
        return bool(
            self.bot.settings.enable_message_content_intent and self.bot.intents.message_content
        )

    async def check_readiness(self, guild: discord.Guild) -> ArchiveReadiness:
        root = self.output_root()
        writable, error = await asyncio.to_thread(_probe_writable_dir, root)

        readable = 0
        inaccessible: list[str] = []
        missing_manage_threads: list[str] = []

        me = guild.me
        channels: list[discord.TextChannel | discord.ForumChannel] = [
            *guild.text_channels,
            *guild.forums,
        ]
        channels.sort(
            key=lambda ch: (
                ch.category.position if ch.category is not None else -1,
                ch.position,
                ch.id,
            )
        )

        for channel in channels:
            if me is None:
                readable += 1
                continue
            perms = channel.permissions_for(me)
            if perms.view_channel and perms.read_message_history:
                readable += 1
                if not perms.manage_threads:
                    missing_manage_threads.append(f"#{channel.name}")
            else:
                inaccessible.append(f"#{channel.name}")

        return ArchiveReadiness(
            message_content_enabled=self.is_message_content_enabled(),
            output_dir=root,
            output_dir_writable=writable,
            output_dir_error=error,
            archive_running=self.is_running(guild.id),
            readable_channels=readable,
            inaccessible_channels=tuple(inaccessible),
            missing_manage_threads_channels=tuple(missing_manage_threads),
        )

    async def list_archives(self) -> list[SavedArchiveSummary]:
        return await asyncio.to_thread(_scan_saved_archives, self.output_root())

    async def archive_guild(
        self,
        guild: discord.Guild,
        *,
        requested_by_user_id: int,
        merge_consecutive: bool = True,
        download_media: bool = True,
        include_threads: bool = True,
        filter_ooc: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> ArchiveRunResult:
        top_channels: list[discord.TextChannel | discord.ForumChannel] = [
            *guild.text_channels,
            *guild.forums,
        ]
        top_channels.sort(
            key=lambda ch: (
                ch.category.position if ch.category is not None else -1,
                ch.position,
                ch.id,
            )
        )
        return await self._run_archive(
            guild=guild,
            root_targets=top_channels,
            scope="guild",
            requested_by_user_id=requested_by_user_id,
            merge_consecutive=merge_consecutive,
            download_media=download_media,
            include_threads=include_threads,
            filter_ooc=filter_ooc,
            progress_cb=progress_cb,
        )

    async def archive_channel(
        self,
        guild: discord.Guild,
        channel: ArchivableChannel,
        *,
        requested_by_user_id: int,
        merge_consecutive: bool = True,
        download_media: bool = True,
        include_threads: bool = True,
        filter_ooc: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> ArchiveRunResult:
        scope = f"channel:{channel.id}"
        return await self._run_archive(
            guild=guild,
            root_targets=[channel],
            scope=scope,
            requested_by_user_id=requested_by_user_id,
            merge_consecutive=merge_consecutive,
            download_media=download_media,
            include_threads=include_threads,
            filter_ooc=filter_ooc,
            progress_cb=progress_cb,
        )

    async def _run_archive(
        self,
        *,
        guild: discord.Guild,
        root_targets: list[ArchivableChannel],
        scope: str,
        requested_by_user_id: int,
        merge_consecutive: bool,
        download_media: bool,
        include_threads: bool,
        filter_ooc: bool,
        progress_cb: ProgressCallback | None,
    ) -> ArchiveRunResult:
        async with self._state_lock:
            if guild.id in self._active_guilds:
                raise ArchiveAlreadyRunningError(
                    f"An archive is already running for **{guild.name}**."
                )
            self._active_guilds.add(guild.id)

        try:
            started_at = datetime.now(UTC)
            output_root_resolved = self.output_root().resolve()
            try:
                output_dir = await asyncio.to_thread(
                    _allocate_run_dir,
                    output_root_resolved,
                    guild.name,
                    guild.id,
                    started_at,
                )
            except OSError as exc:
                raise ArchiveConfigurationError(
                    f"Could not create archive output directory under {output_root_resolved}: {exc}"
                ) from exc

            media_root = output_dir / "media"
            records: list[ChannelArchiveRecord] = []
            skipped: list[SkippedChannel] = []
            total_messages = 0
            total_media_downloaded = 0
            total_media_failed = 0

            # Build ordered queue of targets (expanding threads when requested).
            work_items: list[ArchivableChannel] = []
            for target in root_targets:
                if isinstance(target, discord.ForumChannel):
                    if include_threads:
                        threads = await self._discover_threads(target, skipped)
                        work_items.extend(threads)
                else:
                    work_items.append(target)
                    if include_threads and isinstance(target, discord.TextChannel):
                        threads = await self._discover_threads(target, skipped)
                        work_items.extend(threads)

            channels_total = len(work_items)

            for channels_done, item in enumerate(work_items):
                if progress_cb is not None:
                    await progress_cb(
                        ArchiveProgress(
                            channels_done=channels_done,
                            channels_total=channels_total,
                            current_channel=f"#{item.name}",
                            messages_archived=total_messages,
                            media_downloaded=total_media_downloaded,
                            media_failed=total_media_failed,
                        )
                    )

                result = await self._archive_single(
                    guild=guild,
                    channel=item,
                    output_root=output_root_resolved,
                    output_dir=output_dir,
                    media_root=media_root,
                    merge_consecutive=merge_consecutive,
                    download_media=download_media,
                    filter_ooc=filter_ooc,
                    skipped=skipped,
                )
                if result is not None:
                    records.append(result)
                    total_messages += result.message_count
                    total_media_downloaded += result.media_count
                    total_media_failed += result.media_failed_count

            completed_at = datetime.now(UTC)
            manifest = ArchiveManifest(
                guild_id=guild.id,
                guild_name=guild.name,
                requested_by_user_id=requested_by_user_id,
                started_at=started_at,
                completed_at=completed_at,
                scope=scope,
                merge_consecutive=merge_consecutive,
                download_media=download_media,
                include_threads=include_threads,
                filter_ooc=filter_ooc,
                channels=tuple(records),
                skipped=tuple(skipped),
                total_messages=total_messages,
                total_media_downloaded=total_media_downloaded,
                total_media_failed=total_media_failed,
            )

            manifest_path = output_dir / "manifest.json"
            readme_path = output_dir / "README.md"
            await asyncio.to_thread(
                _write_manifest_and_readme,
                manifest,
                manifest_path,
                readme_path,
                output_root_resolved,
            )

            if progress_cb is not None:
                await progress_cb(
                    ArchiveProgress(
                        channels_done=channels_total,
                        channels_total=channels_total,
                        current_channel="Complete",
                        messages_archived=total_messages,
                        media_downloaded=total_media_downloaded,
                        media_failed=total_media_failed,
                    )
                )

            return ArchiveRunResult(
                manifest=manifest,
                output_dir=output_dir,
                readme_path=readme_path,
                manifest_path=manifest_path,
            )
        finally:
            async with self._state_lock:
                self._active_guilds.discard(guild.id)

    async def _discover_threads(
        self,
        channel: discord.TextChannel | discord.ForumChannel,
        skipped: list[SkippedChannel],
    ) -> list[discord.Thread]:
        _, category_name = _channel_category(channel)
        kind = _channel_kind(channel)
        found: dict[int, discord.Thread] = {thread.id: thread for thread in channel.threads}

        if isinstance(channel, discord.TextChannel):
            listing_specs: list[tuple[bool | None, str]] = [
                (False, "public archived threads"),
                (True, "private archived threads"),
            ]
        else:
            listing_specs = [(None, "archived forum posts")]

        for private_flag, label in listing_specs:
            try:
                if private_flag is None:
                    iterator = channel.archived_threads(limit=None).__aiter__()
                else:
                    iterator = channel.archived_threads(
                        limit=None, private=private_flag
                    ).__aiter__()
                while True:
                    try:
                        thread = await asyncio.wait_for(
                            iterator.__anext__(), timeout=HISTORY_FETCH_TIMEOUT_SECONDS
                        )
                    except StopAsyncIteration:
                        break
                    found[thread.id] = thread
            except (
                discord.Forbidden,
                discord.HTTPException,
                aiohttp.ClientError,
                OSError,
                TimeoutError,
            ) as exc:
                skipped.append(
                    SkippedChannel(
                        channel_id=channel.id,
                        name=channel.name,
                        kind=f"{kind}_threads",
                        category_name=category_name,
                        reason=f"Could not list {label}: {exc}",
                    )
                )

        epoch = datetime.min.replace(tzinfo=UTC)
        return sorted(
            found.values(),
            key=lambda thr: (
                _to_utc(thr.created_at) if thr.created_at is not None else epoch,
                thr.id,
            ),
        )

    async def _archive_single(
        self,
        *,
        guild: discord.Guild,
        channel: discord.TextChannel | discord.Thread,
        output_root: Path,
        output_dir: Path,
        media_root: Path,
        merge_consecutive: bool,
        download_media: bool,
        filter_ooc: bool,
        skipped: list[SkippedChannel],
    ) -> ChannelArchiveRecord | None:
        category_id, category_name = _channel_category(channel)
        kind = _channel_kind(channel)
        is_thread = isinstance(channel, discord.Thread)

        if guild.me is not None:
            try:
                perms = channel.permissions_for(guild.me)
            except discord.ClientException as exc:
                skipped.append(
                    SkippedChannel(
                        channel_id=channel.id,
                        name=channel.name,
                        kind=kind,
                        category_name=category_name,
                        reason=f"Could not inspect permissions: {exc}",
                    )
                )
                return None
            if not (perms.view_channel and perms.read_message_history):
                skipped.append(
                    SkippedChannel(
                        channel_id=channel.id,
                        name=channel.name,
                        kind=kind,
                        category_name=category_name,
                        reason="Missing View Channel or Read Message History permission",
                    )
                )
                return None

        raw_messages: list[discord.Message] = []
        try:
            iterator = channel.history(limit=None, oldest_first=True).__aiter__()
            while True:
                try:
                    message = await asyncio.wait_for(
                        iterator.__anext__(), timeout=HISTORY_FETCH_TIMEOUT_SECONDS
                    )
                except StopAsyncIteration:
                    break
                raw_messages.append(message)
        except (
            discord.Forbidden,
            discord.HTTPException,
            aiohttp.ClientError,
            OSError,
            TimeoutError,
        ) as exc:
            skipped.append(
                SkippedChannel(
                    channel_id=channel.id,
                    name=channel.name,
                    kind=kind,
                    category_name=category_name,
                    reason=f"Failed to read message history: {exc}",
                )
            )
            return None

        archived_messages: list[ArchivedMessage] = []
        media_downloaded = 0
        media_failed = 0
        channel_media_dir = media_root / str(channel.id)

        if download_media and raw_messages:
            (
                boundary_resolved,
                prevalidated_dir,
                dir_error,
                used_filenames,
            ) = await asyncio.to_thread(
                _prepare_channel_media_dir,
                output_root,
                media_root,
                channel_media_dir,
            )
            jobs, media_outcomes, media_failed = self._plan_channel_media_jobs(
                raw_messages,
                channel_media_dir=channel_media_dir,
                used_filenames=used_filenames,
                dir_error=dir_error,
            )
            download_results = await self._run_media_downloads(
                jobs,
                media_root=media_root,
                output_root=output_root,
                boundary_resolved=boundary_resolved,
                prevalidated_dir=prevalidated_dir,
            )
            for job, (ok, err) in zip(jobs, download_results, strict=True):
                if ok:
                    media_outcomes[job.key] = (job.rel_path, None)
                    media_downloaded += 1
                else:
                    media_outcomes[job.key] = (None, err)
                    media_failed += 1
            archived_messages = [
                self._build_archived_message(msg_idx, msg, media_outcomes)
                for msg_idx, msg in enumerate(raw_messages)
            ]
        else:
            archived_messages = [
                self._build_archived_message(msg_idx, msg, {})
                for msg_idx, msg in enumerate(raw_messages)
            ]

        cat_slug = (
            sanitize_slug(category_name, fallback="uncategorized")
            if category_name
            else "uncategorized"
        )
        ch_slug = sanitize_slug(channel.name, fallback="channel")

        if is_thread:
            json_relpath = f"raw/{cat_slug}/threads/{ch_slug}_{channel.id}.json"
            markdown_relpath = f"stories/{cat_slug}/threads/{ch_slug}_{channel.id}.md"
            media_rel_prefix = "../../../media"
            parent_channel_id = channel.parent_id
            topic = None
            position = 0
            archived_flag = bool(channel.archived)
            locked_flag = bool(channel.locked)
        else:
            json_relpath = f"raw/{cat_slug}/{ch_slug}_{channel.id}.json"
            markdown_relpath = f"stories/{cat_slug}/{ch_slug}_{channel.id}.md"
            media_rel_prefix = "../../media"
            parent_channel_id = None
            topic = channel.topic
            position = channel.position
            archived_flag = False
            locked_flag = False

        channel_meta: dict[str, Any] = {
            "channel_id": channel.id,
            "name": channel.name,
            "kind": kind,
            "category_id": category_id,
            "category_name": category_name,
            "parent_channel_id": parent_channel_id,
            "topic": topic,
            "position": position,
            "archived": archived_flag,
            "locked": locked_flag,
        }

        await asyncio.to_thread(
            _write_channel_outputs,
            output_dir,
            json_relpath,
            markdown_relpath,
            channel_meta,
            archived_messages,
            output_root=output_root,
            channel_name=channel.name,
            guild_name=guild.name,
            category_name=category_name,
            topic=topic,
            merge_consecutive=merge_consecutive,
            filter_ooc=filter_ooc,
            media_rel_prefix=media_rel_prefix,
        )

        return ChannelArchiveRecord(
            channel_id=channel.id,
            name=channel.name,
            kind=kind,
            category_id=category_id,
            category_name=category_name,
            parent_channel_id=parent_channel_id,
            topic=topic,
            position=position,
            archived=archived_flag,
            locked=locked_flag,
            message_count=len(archived_messages),
            media_count=media_downloaded,
            media_failed_count=media_failed,
            json_relpath=json_relpath,
            markdown_relpath=markdown_relpath,
        )

    @staticmethod
    def _plan_channel_media_jobs(
        raw_messages: list[discord.Message],
        *,
        channel_media_dir: Path,
        used_filenames: set[str],
        dir_error: str | None,
    ) -> tuple[
        list[_MediaDownloadJob],
        dict[tuple[int, str, int], tuple[str | None, str | None]],
        int,
    ]:
        jobs: list[_MediaDownloadJob] = []
        outcomes: dict[tuple[int, str, int], tuple[str | None, str | None]] = {}
        failed = 0

        def _allocate_target(
            msg_id: int,
            media_index: int,
            original_name: str,
        ) -> tuple[str, Path, int]:
            while True:
                filename = safe_media_filename(msg_id, media_index, original_name)
                media_index += 1
                if filename not in used_filenames:
                    used_filenames.add(filename)
                    return (filename, channel_media_dir / filename, media_index)

        def _plan_container(
            msg_idx: int,
            msg_id: int,
            channel_id: int,
            container: Any,
            key_prefix: str,
            media_index: int,
        ) -> int:
            nonlocal failed
            for att_idx, att in enumerate(getattr(container, "attachments", None) or ()):
                key = (msg_idx, f"{key_prefix}attachment", att_idx)
                filename, target, media_index = _allocate_target(msg_id, media_index, att.filename)
                if not _is_allowed_media_url(att.url):
                    outcomes[key] = (None, "Disallowed media host or scheme")
                    failed += 1
                elif dir_error is not None:
                    outcomes[key] = (None, dir_error)
                    failed += 1
                else:
                    jobs.append(
                        _MediaDownloadJob(
                            url=att.url,
                            target_path=target,
                            rel_path=f"{channel_id}/{filename}",
                            key=key,
                        )
                    )

            for emb_idx, emb in enumerate(getattr(container, "embeds", None) or ()):
                image_url = emb.image.url if emb.image and emb.image.url else None
                if image_url and _is_allowed_media_url(image_url):
                    key = (msg_idx, f"{key_prefix}embed_image", emb_idx)
                    filename, target, media_index = _allocate_target(
                        msg_id,
                        media_index,
                        _safe_url_path(image_url) or f"embed_image_{emb_idx}.png",
                    )
                    if dir_error is not None:
                        outcomes[key] = (None, dir_error)
                        failed += 1
                    else:
                        jobs.append(
                            _MediaDownloadJob(
                                url=image_url,
                                target_path=target,
                                rel_path=f"{channel_id}/{filename}",
                                key=key,
                            )
                        )

                thumbnail_url = emb.thumbnail.url if emb.thumbnail and emb.thumbnail.url else None
                if thumbnail_url and _is_allowed_media_url(thumbnail_url):
                    key = (msg_idx, f"{key_prefix}embed_thumbnail", emb_idx)
                    filename, target, media_index = _allocate_target(
                        msg_id,
                        media_index,
                        _safe_url_path(thumbnail_url) or f"embed_thumb_{emb_idx}.png",
                    )
                    if dir_error is not None:
                        outcomes[key] = (None, dir_error)
                        failed += 1
                    else:
                        jobs.append(
                            _MediaDownloadJob(
                                url=thumbnail_url,
                                target_path=target,
                                rel_path=f"{channel_id}/{filename}",
                                key=key,
                            )
                        )

            for stk_idx, stk in enumerate(getattr(container, "stickers", None) or ()):
                sticker_url = getattr(stk, "url", None)
                if sticker_url and _is_allowed_media_url(sticker_url):
                    key = (msg_idx, f"{key_prefix}sticker", stk_idx)
                    filename, target, media_index = _allocate_target(
                        msg_id,
                        media_index,
                        _safe_url_path(sticker_url) or f"sticker_{stk.id}.png",
                    )
                    if dir_error is not None:
                        outcomes[key] = (None, dir_error)
                        failed += 1
                    else:
                        jobs.append(
                            _MediaDownloadJob(
                                url=sticker_url,
                                target_path=target,
                                rel_path=f"{channel_id}/{filename}",
                                key=key,
                            )
                        )

            return media_index

        for msg_idx, msg in enumerate(raw_messages):
            media_index = 0
            msg_id = msg.id
            channel_id = msg.channel.id
            media_index = _plan_container(msg_idx, msg_id, channel_id, msg, "", media_index)
            for snap_idx, snap in enumerate(getattr(msg, "message_snapshots", None) or ()):
                media_index = _plan_container(
                    msg_idx,
                    msg_id,
                    channel_id,
                    snap,
                    f"snapshot:{snap_idx}:",
                    media_index,
                )

        return (jobs, outcomes, failed)

    async def _run_media_downloads(
        self,
        jobs: list[_MediaDownloadJob],
        *,
        media_root: Path,
        output_root: Path | None,
        boundary_resolved: Path,
        prevalidated_dir: Path | None,
    ) -> list[tuple[bool, str | None]]:
        if not jobs:
            return []

        semaphore = asyncio.Semaphore(MEDIA_DOWNLOAD_CONCURRENCY)
        results: list[tuple[bool, str | None]] = [(False, "Download did not run")] * len(jobs)
        next_idx = 0

        async def _worker() -> None:
            nonlocal next_idx
            while True:
                if next_idx >= len(jobs):
                    return
                idx = next_idx
                next_idx += 1
                job = jobs[idx]
                async with semaphore:
                    results[idx] = await self._download_media_file(
                        job.url,
                        job.target_path,
                        media_root,
                        output_root=output_root,
                        boundary_resolved=boundary_resolved,
                        prevalidated_dir=prevalidated_dir,
                    )

        worker_count = min(MEDIA_DOWNLOAD_CONCURRENCY, len(jobs))
        workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        try:
            await asyncio.gather(*workers)
            return results
        except BaseException:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

    @staticmethod
    def _build_media_entities(
        msg_idx: int,
        container: Any,
        media_outcomes: dict[tuple[int, str, int], tuple[str | None, str | None]],
        key_prefix: str = "",
    ) -> tuple[
        tuple[ArchivedAttachment, ...],
        tuple[ArchivedEmbed, ...],
        tuple[ArchivedSticker, ...],
    ]:
        attachments: list[ArchivedAttachment] = []
        for att_idx, att in enumerate(getattr(container, "attachments", None) or ()):
            local_path, download_error = media_outcomes.get(
                (msg_idx, f"{key_prefix}attachment", att_idx), (None, None)
            )
            is_spoiler_fn = getattr(att, "is_spoiler", None)
            spoiler = (
                bool(is_spoiler_fn())
                if callable(is_spoiler_fn)
                else bool(getattr(att, "spoiler", False))
            )
            attachments.append(
                ArchivedAttachment(
                    id=att.id,
                    filename=att.filename,
                    content_type=att.content_type,
                    size=att.size,
                    url=att.url,
                    local_path=local_path,
                    download_error=download_error,
                    description=getattr(att, "description", None),
                    spoiler=spoiler,
                    width=getattr(att, "width", None),
                    height=getattr(att, "height", None),
                )
            )

        embeds: list[ArchivedEmbed] = []
        for emb_idx, emb in enumerate(getattr(container, "embeds", None) or ()):
            image_url = emb.image.url if emb.image and emb.image.url else None
            thumbnail_url = emb.thumbnail.url if emb.thumbnail and emb.thumbnail.url else None
            image_local_path, _ = media_outcomes.get(
                (msg_idx, f"{key_prefix}embed_image", emb_idx), (None, None)
            )
            thumbnail_local_path, _ = media_outcomes.get(
                (msg_idx, f"{key_prefix}embed_thumbnail", emb_idx), (None, None)
            )
            embeds.append(
                ArchivedEmbed(
                    title=emb.title,
                    description=emb.description,
                    url=emb.url,
                    author_name=emb.author.name if emb.author else None,
                    footer_text=emb.footer.text if emb.footer else None,
                    image_url=image_url,
                    image_local_path=image_local_path,
                    thumbnail_url=thumbnail_url,
                    thumbnail_local_path=thumbnail_local_path,
                    fields=tuple((f.name or "", f.value or "") for f in emb.fields),
                )
            )

        stickers: list[ArchivedSticker] = []
        for stk_idx, stk in enumerate(getattr(container, "stickers", None) or ()):
            sticker_url = getattr(stk, "url", None)
            local_path, _ = media_outcomes.get(
                (msg_idx, f"{key_prefix}sticker", stk_idx), (None, None)
            )
            stickers.append(
                ArchivedSticker(
                    id=stk.id,
                    name=stk.name,
                    format_type=getattr(stk.format, "name", str(stk.format)),
                    url=sticker_url,
                    local_path=local_path,
                )
            )

        return (tuple(attachments), tuple(embeds), tuple(stickers))

    @classmethod
    def _build_archived_message(
        cls,
        msg_idx: int,
        msg: discord.Message,
        media_outcomes: dict[tuple[int, str, int], tuple[str | None, str | None]],
    ) -> ArchivedMessage:
        attachments, embeds, stickers = cls._build_media_entities(msg_idx, msg, media_outcomes)

        snapshots: list[ArchivedMessageSnapshot] = []
        for snap_idx, snap in enumerate(getattr(msg, "message_snapshots", None) or ()):
            snap_attachments, snap_embeds, snap_stickers = cls._build_media_entities(
                msg_idx,
                snap,
                media_outcomes,
                key_prefix=f"snapshot:{snap_idx}:",
            )
            snap_created = getattr(snap, "created_at", None)
            snap_edited = getattr(snap, "edited_at", None)
            snap_type = getattr(snap, "type", None)
            snap_flags_obj = getattr(snap, "flags", None)
            snapshots.append(
                ArchivedMessageSnapshot(
                    content=getattr(snap, "content", None) or "",
                    created_at=_to_utc(snap_created) if snap_created is not None else None,
                    edited_at=_to_utc(snap_edited) if snap_edited is not None else None,
                    message_type=(
                        getattr(snap_type, "name", str(snap_type))
                        if snap_type is not None
                        else "default"
                    ),
                    flags=int(getattr(snap_flags_obj, "value", 0) or 0),
                    attachments=snap_attachments,
                    embeds=snap_embeds,
                    stickers=snap_stickers,
                )
            )

        poll_obj = getattr(msg, "poll", None)
        archived_poll: ArchivedPoll | None = None
        if poll_obj is not None:
            poll_answers: list[ArchivedPollAnswer] = []
            for ans in getattr(poll_obj, "answers", None) or ():
                emoji_obj = getattr(ans, "emoji", None)
                poll_answers.append(
                    ArchivedPollAnswer(
                        id=int(ans.id),
                        text=getattr(ans, "text", None),
                        emoji=str(emoji_obj) if emoji_obj is not None else None,
                        vote_count=int(getattr(ans, "vote_count", 0) or 0),
                        victor=bool(getattr(ans, "victor", False)),
                    )
                )
            question_raw = getattr(poll_obj, "question", None)
            expires_raw = getattr(poll_obj, "expires_at", None)
            finalized_attr = getattr(poll_obj, "is_finalized", False)
            finalized = bool(finalized_attr()) if callable(finalized_attr) else bool(finalized_attr)
            archived_poll = ArchivedPoll(
                question=str(question_raw) if question_raw is not None else None,
                answers=tuple(poll_answers),
                multiple=bool(getattr(poll_obj, "multiple", False)),
                expires_at=_to_utc(expires_raw) if expires_raw is not None else None,
                total_votes=int(getattr(poll_obj, "total_votes", 0) or 0),
                finalized=finalized,
            )

        reactions = tuple(
            ArchivedReaction(emoji=str(rx.emoji), count=rx.count) for rx in msg.reactions
        )
        ref = msg.reference
        reply_to = ref.message_id if ref is not None and ref.message_id is not None else None
        reply_to_channel_id = getattr(ref, "channel_id", None) if ref is not None else None
        reply_to_guild_id = getattr(ref, "guild_id", None) if ref is not None else None
        flags_obj = getattr(msg, "flags", None)
        flags_value = int(getattr(flags_obj, "value", 0) or 0)
        author = msg.author
        return ArchivedMessage(
            id=msg.id,
            channel_id=msg.channel.id,
            author_id=author.id,
            author_name=author.name,
            author_display_name=author.display_name,
            author_is_bot=bool(author.bot),
            webhook_id=msg.webhook_id,
            created_at=_to_utc(msg.created_at),
            edited_at=_to_utc(msg.edited_at) if msg.edited_at is not None else None,
            content=msg.content or "",
            pinned=bool(msg.pinned),
            message_type=getattr(msg.type, "name", str(msg.type)),
            flags=flags_value,
            reply_to_message_id=reply_to,
            reply_to_channel_id=reply_to_channel_id,
            reply_to_guild_id=reply_to_guild_id,
            attachments=attachments,
            embeds=embeds,
            stickers=stickers,
            reactions=reactions,
            snapshots=tuple(snapshots),
            poll=archived_poll,
        )

    async def _download_media_file(
        self,
        url: str,
        target_path: Path,
        media_root: Path,
        *,
        output_root: Path | None = None,
        boundary_resolved: Path | None = None,
        prevalidated_dir: Path | None = None,
    ) -> tuple[bool, str | None]:
        if not _is_allowed_media_url(url):
            return (False, "Disallowed media host or scheme")

        effective_boundary = (
            boundary_resolved
            if boundary_resolved is not None
            else (output_root if output_root is not None else media_root).resolve()
        )
        try:
            if prevalidated_dir is None or target_path.parent != prevalidated_dir:
                if output_root is not None:
                    _validate_contained_relpath(media_root, effective_boundary, "media directory")
                _validate_contained_relpath(target_path, effective_boundary, "media directory")
            else:
                name = target_path.name
                if (
                    not name
                    or name in {".", ".."}
                    or "/" in name
                    or "\\" in name
                    or _is_link_or_junction(target_path)
                ):
                    raise ArchiveConfigurationError(
                        f"Resolved path escapes media directory: {target_path}"
                    )
        except ArchiveConfigurationError as exc:
            return (False, str(exc))

        session = self.bot.http_session
        if session is None:
            return (False, "HTTP session is not initialized")

        loop = asyncio.get_running_loop()
        cancel_event = threading.Event()
        handle_lock = threading.Lock()
        handle_box: list[Any] = []
        open_started = False
        write_started = False
        close_started = False
        open_fut: asyncio.Future[Any] | None = None
        write_fut: asyncio.Future[Any] | None = None
        close_fut: asyncio.Future[Any] | None = None

        def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
            if not fut.cancelled():
                with contextlib.suppress(BaseException):
                    fut.exception()

        def _open_target() -> Any:
            nonlocal open_started
            with handle_lock:
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                open_started = True
            fh = _open_file_contained(
                target_path,
                effective_boundary,
                label="media directory",
            )
            with handle_lock:
                if cancel_event.is_set():
                    with contextlib.suppress(OSError):
                        fh.close()
                    _safe_unlink_contained(target_path, effective_boundary)
                    raise asyncio.CancelledError
                handle_box.append(fh)
                return fh

        def _write_chunk(fh: Any, data: bytes) -> int:
            nonlocal write_started
            with handle_lock:
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                write_started = True
            return int(fh.write(data))

        def _close_target() -> None:
            nonlocal close_started
            to_close: Any = None
            with handle_lock:
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                close_started = True
                if handle_box:
                    to_close = handle_box.pop()
            if to_close is not None:
                to_close.close()

        def _pop_and_close() -> None:
            to_close: Any = None
            with handle_lock:
                if handle_box:
                    to_close = handle_box.pop()
            if to_close is not None:
                with contextlib.suppress(OSError):
                    to_close.close()

        async def _cleanup_and_unlink() -> None:
            with handle_lock:
                cancel_event.set()
                pending: list[asyncio.Future[Any]] = []
                if open_fut is not None and open_started:
                    pending.append(open_fut)
                if write_fut is not None and write_started:
                    pending.append(write_fut)
                if close_fut is not None and close_started:
                    pending.append(close_fut)
            for fut in pending:
                while not fut.done():
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await asyncio.shield(fut)
                _consume_future_exception(fut)
            _pop_and_close()
            _safe_unlink_contained(target_path, effective_boundary)

        timeout = aiohttp.ClientTimeout(
            total=MEDIA_DOWNLOAD_TOTAL_TIMEOUT_SECONDS,
            sock_connect=MEDIA_SOCK_CONNECT_TIMEOUT_SECONDS,
            sock_read=MEDIA_SOCK_READ_TIMEOUT_SECONDS,
        )
        handle: Any = None
        try:
            async with session.get(url, timeout=timeout, allow_redirects=False) as response:
                if response.status != 200:
                    return (False, f"HTTP {response.status}")
                if (
                    response.content_length is not None
                    and response.content_length > MAX_MEDIA_BYTES
                ):
                    return (False, "Exceeds 100 MB limit")

                with handle_lock:
                    open_started = False
                open_fut = loop.run_in_executor(None, _open_target)
                open_fut.add_done_callback(_consume_future_exception)
                handle = await asyncio.shield(open_fut)
                open_fut = None
                bytes_written = 0
                write_buf = bytearray()

                async def _flush_buffer() -> None:
                    nonlocal write_fut, write_started
                    payload = bytes(write_buf)
                    write_buf.clear()
                    with handle_lock:
                        write_started = False
                    write_fut = loop.run_in_executor(None, _write_chunk, handle, payload)
                    write_fut.add_done_callback(_consume_future_exception)
                    await asyncio.shield(write_fut)
                    write_fut = None

                async for chunk in response.content.iter_chunked(MEDIA_CHUNK_SIZE):
                    if not chunk:
                        continue
                    bytes_written += len(chunk)
                    if bytes_written > MAX_MEDIA_BYTES:
                        _pop_and_close()
                        handle = None
                        _safe_unlink_contained(target_path, effective_boundary)
                        return (False, "Exceeds 100 MB limit")
                    write_buf.extend(chunk)
                    if len(write_buf) >= MEDIA_WRITE_BUFFER_BYTES:
                        await _flush_buffer()

                if write_buf:
                    await _flush_buffer()

                with handle_lock:
                    close_started = False
                close_fut = loop.run_in_executor(None, _close_target)
                close_fut.add_done_callback(_consume_future_exception)
                await asyncio.shield(close_fut)
                close_fut = None
                handle = None
                return (True, None)
        except (
            ArchiveConfigurationError,
            aiohttp.ClientError,
            TimeoutError,
            OSError,
            ValueError,
        ) as exc:
            await _cleanup_and_unlink()
            handle = None
            return (False, str(exc) or exc.__class__.__name__)
        except BaseException:
            await _cleanup_and_unlink()
            handle = None
            raise
