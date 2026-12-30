"""Pure mapping logic for Radarr/Sonarr search results and requests.

Kept dependency-free of aiohttp and discord.py so the JSON-shape assumptions
here — which fields exist, which can be missing — are covered by fast unit
tests instead of only being exercised by a live HTTP call. `services/radarr.py`
and `services/sonarr.py` do the network I/O and hand this module raw dicts.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

_MOVIE_SEARCH_COMMANDS = frozenset({"MoviesSearch"})
_MOVIE_REFRESH_COMMANDS = frozenset({"RefreshMovie"})
_TV_SEARCH_COMMANDS = frozenset({"MissingEpisodeSearch", "SeriesSearch", "SeasonSearch"})
_TV_REFRESH_COMMANDS = frozenset({"RefreshSeries"})
_ACTIVE_COMMAND_STATUSES = frozenset({"queued", "started"})
_FINISHED_COMMAND_STATUSES = frozenset({"completed"})
_CLOCK_SKEW_TOLERANCE = timedelta(seconds=30)
_MAX_ROW_TITLE_CHARS = 120
_MAX_ROW_TITLE_ESCAPED_CHARS = 180
_MAX_ROW_REQUESTER_CHARS = 40
_MAX_ROW_REQUESTER_ESCAPED_CHARS = 60


class MediaState(StrEnum):
    NOT_IN_LIBRARY = "not_in_library"
    IN_LIBRARY = "in_library"
    SEARCHING = "searching"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    IMPORT_PENDING = "import_pending"
    STALLED = "stalled"
    UNRELEASED = "unreleased"
    NOT_MONITORED = "not_monitored"
    NOT_FOUND = "not_found"
    REMOVED = "removed"
    UNAVAILABLE = "unavailable"


_QUEUE_STATE_PRIORITY: dict[MediaState, int] = {
    MediaState.DOWNLOADING: 4,
    MediaState.IMPORT_PENDING: 3,
    MediaState.QUEUED: 2,
    MediaState.STALLED: 1,
}


@dataclass(frozen=True, slots=True)
class MediaStatusInfo:
    """Resolved live status of a movie or series without any raw Arr metadata."""

    state: MediaState
    progress_percent: float | None = None
    time_left: str | None = None
    episode_file_count: int | None = None
    episode_count: int | None = None
    queue_count: int = 0
    release_status: str | None = None


@dataclass(frozen=True, slots=True)
class RequestRow:
    """One formatted row for the media requests status listing."""

    title: str
    year: int | None
    media_type: str
    status: MediaStatusInfo
    created_at: datetime
    requester_id: int | None = None
    requester_name: str | None = None

    @property
    def display_title(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


@dataclass(frozen=True, slots=True)
class MediaCandidate:
    """One search result from a Radarr/Sonarr lookup, ready to show or add."""

    title: str
    year: int | None
    poster_url: str | None
    imdb_id: str | None
    tmdb_id: int | None
    tvdb_id: int | None
    #: Radarr/Sonarr's own id for this title. 0 (or missing) means it is not
    #: yet in that app's library — that is also how `already_in_library` is
    #: derived, rather than trusting a separate flag either API might change.
    external_id: int
    already_in_library: bool
    #: Set only for a title already in the library — Radarr/Sonarr's lookup
    #: returns the full existing record (including its folder) for anything
    #: already added, and nothing folder-related for a title that isn't.
    #: `None` for anything not yet added, which can never be in a hidden
    #: folder because it has no folder at all yet.
    root_folder_path: str | None
    path: str | None = None
    has_file: bool | None = None
    is_available: bool | None = None
    media_status: str | None = None
    monitored: bool | None = None
    episode_file_count: int | None = None
    episode_count: int | None = None

    @property
    def imdb_url(self) -> str | None:
        return f"https://www.imdb.com/title/{self.imdb_id}/" if self.imdb_id else None

    @property
    def display_title(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def _poster_url(raw: dict) -> str | None:
    """Radarr/Sonarr both put a convenience `remotePoster`, but it is not
    always present — fall back to scanning the `images` list for the same
    thing, which is always there when a poster exists at all."""
    remote_poster = raw.get("remotePoster")
    if remote_poster:
        return str(remote_poster)
    for image in raw.get("images") or []:
        if image.get("coverType") == "poster":
            url = image.get("remoteUrl") or image.get("url")
            if url:
                return str(url)
    return None


def _candidate(raw: dict) -> MediaCandidate:
    external_id = raw.get("id") or 0
    stats = raw.get("statistics")
    episode_file_count: int | None = None
    episode_count: int | None = None
    if isinstance(stats, dict):
        if stats.get("episodeFileCount") is not None:
            episode_file_count = int(stats["episodeFileCount"])
        if stats.get("episodeCount") is not None:
            episode_count = int(stats["episodeCount"])
    return MediaCandidate(
        title=str(raw.get("title") or "Unknown title"),
        year=raw.get("year") or None,
        poster_url=_poster_url(raw),
        imdb_id=raw.get("imdbId") or None,
        tmdb_id=raw.get("tmdbId") or None,
        tvdb_id=raw.get("tvdbId") or None,
        external_id=external_id,
        already_in_library=bool(external_id),
        root_folder_path=raw.get("rootFolderPath") or None,
        path=raw.get("path") or None,
        has_file=bool(raw["hasFile"]) if raw.get("hasFile") is not None else None,
        is_available=bool(raw["isAvailable"]) if raw.get("isAvailable") is not None else None,
        media_status=str(raw["status"]) if raw.get("status") else None,
        monitored=bool(raw["monitored"]) if raw.get("monitored") is not None else None,
        episode_file_count=episode_file_count,
        episode_count=episode_count,
    )


def parse_radarr_lookup(raw_results: list[dict]) -> list[MediaCandidate]:
    return [_candidate(raw) for raw in raw_results]


def parse_sonarr_lookup(raw_results: list[dict]) -> list[MediaCandidate]:
    return [_candidate(raw) for raw in raw_results]


def build_radarr_add_payload(
    candidate: MediaCandidate, *, quality_profile_id: int, root_folder: str
) -> dict:
    """The body for `POST /api/v3/movie`. `searchForMovie` starts the download
    immediately instead of leaving the movie added-but-unmonitored."""
    return {
        "title": candidate.title,
        "tmdbId": candidate.tmdb_id,
        "year": candidate.year,
        "qualityProfileId": quality_profile_id,
        "rootFolderPath": root_folder,
        "monitored": True,
        "addOptions": {"searchForMovie": True},
    }


def build_sonarr_add_payload(
    candidate: MediaCandidate, *, quality_profile_id: int, root_folder: str
) -> dict:
    """The body for `POST /api/v3/series`. Donovan chose whole-series requests
    over per-season selection, so every season is monitored and searched."""
    return {
        "title": candidate.title,
        "tvdbId": candidate.tvdb_id,
        "qualityProfileId": quality_profile_id,
        "rootFolderPath": root_folder,
        "seasonFolder": True,
        "monitored": True,
        "addOptions": {"monitor": "all", "searchForMissingEpisodes": True},
    }


def movie_is_downloaded(record: dict) -> bool:
    """A Radarr movie record (`GET /api/v3/movie/{id}`) has `hasFile` set the
    moment the file lands, before any history/queue plumbing gets involved —
    the cheapest possible signal for the daily poller to check."""
    return bool(record.get("hasFile"))


def series_is_downloaded(record: dict) -> bool:
    """A Sonarr series record (`GET /api/v3/series/{id}`) carries a
    `statistics` block with episode counts. Complete means every monitored
    episode has a file — an empty/zero-episode series (metadata not refreshed
    yet) is deliberately not counted as complete."""
    stats = record.get("statistics") or {}
    episode_count = stats.get("episodeCount") or 0
    file_count = stats.get("episodeFileCount") or 0
    return episode_count > 0 and file_count >= episode_count


def _normalize_path(path: str) -> str:
    """Loose enough to match `/movies` against `/movies/` without pulling in a
    real path library — Radarr/Sonarr run on Linux, so this is not chasing
    Windows-style separators or drive letters."""
    return path.rstrip("/").lower()


def _path_in_hidden(path: str, hidden_normalized: set[str]) -> bool:
    normalized = _normalize_path(path)
    return normalized in hidden_normalized or any(
        normalized.startswith(hidden + "/") for hidden in hidden_normalized
    )


def record_is_in_hidden_folder(record: dict, hidden_root_folders: frozenset[str]) -> bool:
    """Return True if a Radarr/Sonarr library record sits in a hidden folder.

    Fails closed when `hidden_root_folders` is non-empty and neither `path`
    nor `rootFolderPath` is present as a non-empty string.
    """
    if not hidden_root_folders:
        return False
    hidden = {_normalize_path(p) for p in hidden_root_folders if p.strip()}
    if not hidden:
        return False
    path = record.get("path")
    root = record.get("rootFolderPath")
    has_path = isinstance(path, str) and bool(path.strip())
    has_root = isinstance(root, str) and bool(root.strip())
    if not has_path and not has_root:
        return True
    if isinstance(path, str) and path.strip() and _path_in_hidden(path, hidden):
        return True
    return isinstance(root, str) and bool(root.strip()) and _path_in_hidden(root, hidden)


def candidate_is_hidden(candidate: MediaCandidate, hidden_root_folders: frozenset[str]) -> bool:
    """Return True if an in-library candidate sits in a hidden folder.

    Candidates not yet in the library (`external_id <= 0`) have no folder and
    are never hidden. In-library candidates fail closed when neither `path`
    nor `root_folder_path` is a non-empty string.
    """
    if not hidden_root_folders or candidate.external_id <= 0:
        return False
    hidden = {_normalize_path(p) for p in hidden_root_folders if p.strip()}
    if not hidden:
        return False
    path = candidate.path
    root = candidate.root_folder_path
    has_path = isinstance(path, str) and bool(path.strip())
    has_root = isinstance(root, str) and bool(root.strip())
    if not has_path and not has_root:
        return True
    if isinstance(path, str) and path.strip() and _path_in_hidden(path, hidden):
        return True
    return isinstance(root, str) and bool(root.strip()) and _path_in_hidden(root, hidden)


def filter_hidden_root_folders(
    candidates: list[MediaCandidate], hidden_root_folders: frozenset[str]
) -> list[MediaCandidate]:
    """Drop any candidate already sitting in a root folder the owner has
    marked hidden — e.g. a private library that should never be searchable,
    requestable, or even show up as "already in library" through the bot.
    """
    if not hidden_root_folders:
        return candidates
    return [c for c in candidates if not candidate_is_hidden(c, hidden_root_folders)]


def record_matches_request_ids(
    record: dict, *, media_type: str, tmdb_id: int | None, tvdb_id: int | None
) -> bool:
    """Verify a fetched Arr record matches the originally requested external id."""
    if media_type == "movie" and tmdb_id is not None:
        return _to_int(record.get("tmdbId")) == tmdb_id
    if media_type == "tv" and tvdb_id is not None:
        return _to_int(record.get("tvdbId")) == tvdb_id
    return True


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_arr_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return _normalize_utc(parsed)


def _to_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _command_matches_target(command: dict, *, media_type: str, external_id: int) -> bool:
    body = command.get("body")
    if not isinstance(body, dict):
        return False
    id_key, ids_key = (
        ("movieId", "movieIds") if media_type == "movie" else ("seriesId", "seriesIds")
    )
    if _to_int(body.get(id_key)) == external_id:
        return True
    multi = body.get(ids_key)
    if isinstance(multi, list):
        return any(_to_int(item) == external_id for item in multi)
    return False


def has_active_search_command(
    commands: Sequence[dict], *, media_type: str, external_id: int
) -> bool:
    """True if any matching search or refresh command is queued or running."""
    names = (
        _MOVIE_SEARCH_COMMANDS | _MOVIE_REFRESH_COMMANDS
        if media_type == "movie"
        else _TV_SEARCH_COMMANDS | _TV_REFRESH_COMMANDS
    )
    for command in commands:
        if not isinstance(command, dict):
            continue
        if command.get("name") not in names:
            continue
        status = str(command.get("status") or "").lower()
        if status not in _ACTIVE_COMMAND_STATUSES:
            continue
        if _command_matches_target(command, media_type=media_type, external_id=external_id):
            return True
    return False


def has_completed_search_command(
    commands: Sequence[dict], *, media_type: str, external_id: int, since: datetime
) -> bool:
    """True if a search (not refresh) command completed at or after `since`."""
    names = _MOVIE_SEARCH_COMMANDS if media_type == "movie" else _TV_SEARCH_COMMANDS
    threshold = _normalize_utc(since) - _CLOCK_SKEW_TOLERANCE
    for command in commands:
        if not isinstance(command, dict):
            continue
        if command.get("name") not in names:
            continue
        status = str(command.get("status") or "").lower()
        if status not in _FINISHED_COMMAND_STATUSES:
            continue
        if not _command_matches_target(command, media_type=media_type, external_id=external_id):
            continue
        timestamp: datetime | None = None
        for key in ("queued", "started", "ended"):
            timestamp = _parse_arr_datetime(command.get(key))
            if timestamp is not None:
                break
        if timestamp is not None and timestamp >= threshold:
            return True
    return False


def has_recent_grab(history_records: Sequence[dict], *, since: datetime) -> bool:
    """True if any grabbed history event occurred at or after `since`."""
    threshold = _normalize_utc(since) - _CLOCK_SKEW_TOLERANCE
    for record in history_records:
        if not isinstance(record, dict):
            continue
        event_type = record.get("eventType")
        if event_type is not None and str(event_type).lower() != "grabbed":
            continue
        grabbed_at = _parse_arr_datetime(record.get("date"))
        if grabbed_at is not None and grabbed_at >= threshold:
            return True
    return False


def _parse_time_left_seconds(raw: str | None) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = raw.strip().split(":")
    if len(parts) != 3:
        return None
    hour_part, minute_part, second_part = parts
    second_whole = second_part.split(".", 1)[0]
    try:
        if "." in hour_part:
            day_str, hour_str = hour_part.split(".", 1)
            days = int(day_str)
            hours = int(hour_str)
        else:
            days = 0
            hours = int(hour_part)
        minutes = int(minute_part)
        seconds = int(second_whole)
    except ValueError:
        return None
    if days < 0 or hours < 0 or not (0 <= minutes < 60) or not (0 <= seconds < 60):
        return None
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return total if total > 0 else None


def format_time_left(raw: str | None) -> str | None:
    """Format an Arr `timeleft` string (`HH:MM:SS` or `D.HH:MM:SS`)."""
    total = _parse_time_left_seconds(raw)
    if total is None:
        return None
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if minutes > 0:
        return f"{minutes}m"
    return "<1m"


def _classify_queue_item(item: dict) -> MediaState:
    status = str(item.get("status") or "").lower()
    td_status = str(item.get("trackedDownloadStatus") or "").lower()
    td_state = str(item.get("trackedDownloadState") or "").lower()
    if (
        td_state in ("importblocked", "failedpending", "failed")
        or status == "failed"
        or td_status == "error"
    ):
        return MediaState.STALLED
    if td_state in ("importpending", "importing") or status == "completed":
        return MediaState.IMPORT_PENDING
    if status == "warning" or td_status == "warning":
        return MediaState.STALLED
    if status in ("queued", "delay", "downloadclientunavailable", "paused"):
        return MediaState.QUEUED
    if status == "downloading" or td_state == "downloading":
        return MediaState.DOWNLOADING
    return MediaState.QUEUED


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _resolve_queue_status(
    queue_records: Sequence[dict],
    *,
    id_key: str,
    external_id: int,
    episode_file_count: int | None = None,
    episode_count: int | None = None,
) -> MediaStatusInfo | None:
    if external_id <= 0:
        return None
    groups: dict[str | tuple[str, int], list[dict]] = {}
    for index, record in enumerate(queue_records):
        if not isinstance(record, dict):
            continue
        if _to_int(record.get(id_key)) != external_id:
            continue
        download_id = record.get("downloadId")
        key: str | tuple[str, int]
        if isinstance(download_id, str) and download_id.strip():
            key = download_id.strip()
        else:
            key = ("_anon", index)
        groups.setdefault(key, []).append(record)

    if not groups:
        return None

    deduped: list[tuple[MediaState, dict]] = []
    for items in groups.values():
        best_state = _classify_queue_item(items[0])
        representative = items[0]
        for item in items[1:]:
            state = _classify_queue_item(item)
            if _QUEUE_STATE_PRIORITY[state] > _QUEUE_STATE_PRIORITY[best_state]:
                best_state = state
                representative = item
        deduped.append((best_state, representative))

    winning_state = max((state for state, _ in deduped), key=lambda s: _QUEUE_STATE_PRIORITY[s])
    progress_percent: float | None = None
    time_left: str | None = None

    if winning_state is MediaState.DOWNLOADING:
        total_size = 0.0
        total_left = 0.0
        max_eta_seconds: int | None = None
        max_eta_raw: str | None = None
        for state, item in deduped:
            if state is not MediaState.DOWNLOADING:
                continue
            size = item.get("size")
            sizeleft = item.get("sizeleft")
            if _is_number(size) and _is_number(sizeleft) and size > 0 and sizeleft >= 0:
                total_size += float(size)
                total_left += float(sizeleft)
            raw_eta = item.get("timeleft")
            eta_seconds = _parse_time_left_seconds(raw_eta if isinstance(raw_eta, str) else None)
            if eta_seconds is not None and (
                max_eta_seconds is None or eta_seconds > max_eta_seconds
            ):
                max_eta_seconds = eta_seconds
                max_eta_raw = raw_eta
        if total_size > 0:
            pct = (1.0 - total_left / total_size) * 100.0
            progress_percent = round(max(0.0, min(100.0, pct)), 1)
        time_left = format_time_left(max_eta_raw)

    return MediaStatusInfo(
        state=winning_state,
        progress_percent=progress_percent,
        time_left=time_left,
        episode_file_count=episode_file_count,
        episode_count=episode_count,
        queue_count=len(deduped),
    )


def resolve_movie_status(
    record: dict,
    *,
    queue_records: Sequence[dict] = (),
    commands: Sequence[dict] = (),
    recent_grab: bool = False,
) -> MediaStatusInfo:
    """Resolve the current status of a Radarr movie record."""
    if movie_is_downloaded(record):
        return MediaStatusInfo(state=MediaState.IN_LIBRARY)
    external_id = _to_int(record.get("id")) or 0
    queue_status = _resolve_queue_status(queue_records, id_key="movieId", external_id=external_id)
    if queue_status is not None:
        return queue_status
    if recent_grab:
        return MediaStatusInfo(state=MediaState.QUEUED)
    if external_id > 0 and has_active_search_command(
        commands, media_type="movie", external_id=external_id
    ):
        return MediaStatusInfo(state=MediaState.SEARCHING)
    if record.get("monitored") is False:
        return MediaStatusInfo(state=MediaState.NOT_MONITORED)
    release_status = str(record["status"]) if record.get("status") else None
    if record.get("isAvailable") is False:
        return MediaStatusInfo(state=MediaState.UNRELEASED, release_status=release_status)
    return MediaStatusInfo(state=MediaState.NOT_FOUND, release_status=release_status)


def resolve_series_status(
    record: dict,
    *,
    queue_records: Sequence[dict] = (),
    commands: Sequence[dict] = (),
    recent_grab: bool = False,
    refresh_finished: bool = True,
) -> MediaStatusInfo:
    """Resolve the current status of a Sonarr series record."""
    stats = record.get("statistics") if isinstance(record.get("statistics"), dict) else {}
    ep_count = int(stats.get("episodeCount") or 0)
    total_ep_count = int(stats.get("totalEpisodeCount") or 0)
    file_count = int(stats.get("episodeFileCount") or 0)
    if series_is_downloaded(record):
        return MediaStatusInfo(
            state=MediaState.IN_LIBRARY,
            episode_file_count=file_count,
            episode_count=ep_count,
        )
    external_id = _to_int(record.get("id")) or 0
    queue_status = _resolve_queue_status(
        queue_records,
        id_key="seriesId",
        external_id=external_id,
        episode_file_count=file_count,
        episode_count=ep_count,
    )
    if queue_status is not None:
        return queue_status
    if recent_grab:
        return MediaStatusInfo(
            state=MediaState.QUEUED,
            episode_file_count=file_count,
            episode_count=ep_count,
        )
    if external_id > 0 and has_active_search_command(
        commands, media_type="tv", external_id=external_id
    ):
        return MediaStatusInfo(
            state=MediaState.SEARCHING,
            episode_file_count=file_count,
            episode_count=ep_count,
        )
    if record.get("monitored") is False:
        return MediaStatusInfo(
            state=MediaState.NOT_MONITORED,
            episode_file_count=file_count,
            episode_count=ep_count,
        )
    raw_status = record.get("status")
    release_status = str(raw_status) if raw_status else None
    if str(raw_status or "").lower() == "upcoming":
        return MediaStatusInfo(
            state=MediaState.UNRELEASED,
            episode_file_count=file_count,
            episode_count=ep_count,
            release_status=release_status,
        )
    if ep_count == 0:
        seasons = record.get("seasons")
        if isinstance(seasons, list):
            regular_seasons = [
                s
                for s in seasons
                if isinstance(s, dict) and (_to_int(s.get("seasonNumber")) or 0) > 0
            ]
            if regular_seasons and all(s.get("monitored") is False for s in regular_seasons):
                return MediaStatusInfo(
                    state=MediaState.NOT_MONITORED,
                    episode_file_count=file_count,
                    episode_count=ep_count,
                )
        if record.get("nextAiring"):
            return MediaStatusInfo(
                state=MediaState.UNRELEASED,
                episode_file_count=file_count,
                episode_count=ep_count,
                release_status=release_status,
            )
        if total_ep_count > 0 and (
            str(raw_status or "").lower() == "ended" or bool(record.get("previousAiring"))
        ):
            return MediaStatusInfo(
                state=MediaState.NOT_MONITORED,
                episode_file_count=file_count,
                episode_count=ep_count,
            )
        if total_ep_count > 0:
            return MediaStatusInfo(
                state=MediaState.UNRELEASED,
                episode_file_count=file_count,
                episode_count=ep_count,
                release_status=release_status,
            )
        if refresh_finished:
            return MediaStatusInfo(
                state=MediaState.UNRELEASED,
                episode_file_count=file_count,
                episode_count=ep_count,
                release_status=release_status,
            )
        return MediaStatusInfo(
            state=MediaState.SEARCHING,
            episode_file_count=file_count,
            episode_count=ep_count,
        )
    return MediaStatusInfo(
        state=MediaState.NOT_FOUND,
        episode_file_count=file_count,
        episode_count=ep_count,
    )


def escape_markdown(text: str) -> str:
    """Escape Discord markdown metacharacters in untrusted text."""
    for char in ("\\", "*", "_", "~", "`", "|", "[", "]"):
        text = text.replace(char, f"\\{char}")
    return text


def _episode_suffix(status: MediaStatusInfo, media_type: str) -> str:
    if (
        media_type == "tv"
        and status.episode_count is not None
        and status.episode_count > 0
        and status.episode_file_count is not None
    ):
        return f" ({status.episode_file_count}/{status.episode_count} episodes)"
    return ""


def _progress_suffix(status: MediaStatusInfo) -> str:
    parts: list[str] = []
    if status.progress_percent is not None:
        parts.append(f"{status.progress_percent:g}%")
    if status.time_left:
        parts.append(f"ETA {status.time_left}")
    return f" ({', '.join(parts)})" if parts else ""


def _is_partial_tv(status: MediaStatusInfo, media_type: str) -> bool:
    return (
        media_type == "tv"
        and status.state is not MediaState.IN_LIBRARY
        and status.episode_file_count is not None
        and status.episode_count is not None
        and 0 < status.episode_file_count < status.episode_count
    )


def _unreleased_label(status: MediaStatusInfo) -> str:
    if str(status.release_status or "").lower() == "incinemas":
        return "in cinemas (not released yet)"
    return "not released yet"


def format_search_status(status: MediaStatusInfo, media_type: str) -> str:
    """Format a status summary for `/request_movie` or `/request_tv` results."""
    ep = _episode_suffix(status, media_type)
    progress = _progress_suffix(status)
    partial = _is_partial_tv(status, media_type)

    if status.state is MediaState.NOT_IN_LIBRARY:
        return "Not in the library — click below to request it."
    if status.state is MediaState.IN_LIBRARY:
        if media_type == "tv":
            counts = (
                f" ({status.episode_file_count}/{status.episode_count})"
                if status.episode_count and status.episode_file_count is not None
                else ""
            )
            return f"✅ **In the library** — all monitored aired episodes{counts}."
        return "✅ **In the library** — ready to watch in Plex."
    if status.state is MediaState.UNAVAILABLE:
        return "ℹ️ **In the library** — live status unavailable right now."
    if status.state is MediaState.REMOVED:
        return "Removed from library."

    prefix = f"**Partially in the library**{ep} — " if partial else "**Requested** — "

    if status.state is MediaState.SEARCHING:
        detail = "searching for remaining episodes." if partial else "searching for a release now."
        return f"🔎 {prefix}{detail}"
    if status.state is MediaState.QUEUED:
        detail = "more episodes queued for download." if partial else "queued for download."
        return f"⏳ {prefix}{detail}"
    if status.state is MediaState.DOWNLOADING:
        detail = f"downloading more{progress}." if partial else f"downloading{progress}."
        return f"⬇️ {prefix}{detail}"
    if status.state is MediaState.IMPORT_PENDING:
        return f"📦 {prefix}downloaded, waiting to import."
    if status.state is MediaState.STALLED:
        return f"⚠️ {prefix}download stalled / needs attention."
    if status.state is MediaState.UNRELEASED:
        icon = "🎬" if str(status.release_status or "").lower() == "incinemas" else "⏳"
        return (
            f"{icon} {prefix}{_unreleased_label(status)}. "
            "Will download automatically once available."
        )
    if status.state is MediaState.NOT_MONITORED:
        if partial:
            return f"⏸️ **Partially in the library**{ep} — not monitored for remaining episodes."
        return "⏸️ **In Radarr/Sonarr (not monitored)** — not actively searching."
    if partial:
        return f"⚠️ {prefix}remaining episodes not found yet."
    if str(status.release_status or "").lower() == "incinemas":
        return (
            f"⚠️ {prefix}media not found yet (currently in cinemas). "
            "Radarr/Sonarr will keep watching."
        )
    return f"⚠️ {prefix}media not found yet. Radarr/Sonarr will keep watching."


def format_request_status(status: MediaStatusInfo, media_type: str) -> str:
    """Format a status badge for `/media requests` rows."""
    ep = _episode_suffix(status, media_type)
    progress = _progress_suffix(status)
    if status.state is MediaState.IN_LIBRARY:
        if media_type == "tv":
            counts = (
                f" ({status.episode_file_count}/{status.episode_count})"
                if status.episode_count and status.episode_file_count is not None
                else ""
            )
            return f"✅ In library — all monitored aired episodes{counts}"
        return "✅ In library"
    if status.state is MediaState.UNRELEASED:
        if str(status.release_status or "").lower() == "incinemas":
            return f"🎬 In cinemas (not released yet){ep}"
        return f"⏳ Not released yet{ep}"
    if status.state is MediaState.NOT_FOUND:
        if str(status.release_status or "").lower() == "incinemas":
            return f"⚠️ Not found yet (in cinemas){ep}"
        return f"⚠️ Not found yet{ep}"
    labels = {
        MediaState.NOT_IN_LIBRARY: "➕ Not in library",
        MediaState.SEARCHING: f"🔎 Searching{ep}",
        MediaState.QUEUED: f"⏳ Queued{ep}",
        MediaState.DOWNLOADING: f"⬇️ Downloading{progress}{ep}",
        MediaState.IMPORT_PENDING: f"📦 Downloaded, waiting to import{ep}",
        MediaState.STALLED: f"⚠️ Stalled{ep}",
        MediaState.NOT_MONITORED: f"⏸️ Not monitored{ep}",
        MediaState.REMOVED: "🗑️ Removed from library",
        MediaState.UNAVAILABLE: "❓ Status unavailable",
    }
    return labels[status.state]


def _truncate_and_escape(text: str, *, max_raw: int, max_escaped: int) -> str:
    raw = text if len(text) <= max_raw else text[: max_raw - 1] + "\u2026"
    escaped = escape_markdown(raw)
    if len(escaped) <= max_escaped:
        return escaped
    limit = min(len(text), max_raw)
    while limit > 1 and len(escape_markdown(text[:limit] + "\u2026")) > max_escaped:
        limit -= 1
    return escape_markdown(text[:limit] + "\u2026")


def format_request_row(row: RequestRow) -> str:
    """Format one request row; emits requester text only when `requester_id` is set."""
    icon = "🎬" if row.media_type == "movie" else "📺"
    title = _truncate_and_escape(
        row.display_title,
        max_raw=_MAX_ROW_TITLE_CHARS,
        max_escaped=_MAX_ROW_TITLE_ESCAPED_CHARS,
    )
    status_text = format_request_status(row.status, row.media_type)
    timestamp = f"<t:{int(row.created_at.timestamp())}:R>"
    line = f"{icon} **{title}** — {status_text} • {timestamp}"
    if row.requester_id is not None:
        requester = f"<@{row.requester_id}>"
        if row.requester_name:
            safe_name = _truncate_and_escape(
                row.requester_name,
                max_raw=_MAX_ROW_REQUESTER_CHARS,
                max_escaped=_MAX_ROW_REQUESTER_ESCAPED_CHARS,
            )
            requester = f"{requester} ({safe_name})"
        line = f"{line} • requested by {requester}"
    return line
