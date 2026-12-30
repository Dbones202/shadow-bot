from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from shadow_bot.cogs.media import (
    _AMBIGUOUS_ADD_FAILURE,
    _DB_RECORD_FAILURE,
    _GENERIC_ADD_FAILURE,
    FOLLOWUP_EDIT_RESERVE_SECONDS,
    FOLLOWUP_MAX_SECONDS,
    FOLLOWUP_POLL_INTERVALS,
    MediaCog,
    MediaRequestsPagerView,
    ResultView,
)
from shadow_bot.domain.media import (
    MediaState,
    MediaStatusInfo,
    RequestRow,
    build_radarr_add_payload,
    build_sonarr_add_payload,
    escape_markdown,
    filter_hidden_root_folders,
    format_request_row,
    format_request_status,
    format_search_status,
    format_time_left,
    has_active_search_command,
    has_completed_search_command,
    movie_is_downloaded,
    parse_radarr_lookup,
    parse_sonarr_lookup,
    record_is_in_hidden_folder,
    record_matches_request_ids,
    resolve_movie_status,
    resolve_series_status,
    series_is_downloaded,
)
from shadow_bot.services._arr_client import (
    ADD_TIMEOUT,
    LOOKUP_TIMEOUT,
    ArrBadRequestError,
    ArrClient,
    ArrError,
    ArrGatewayTimeoutError,
    ArrNotFoundError,
)
from shadow_bot.services.radarr import RadarrClient
from shadow_bot.services.sonarr import SonarrClient

RADARR_RESULT = {
    "title": "Arrival",
    "year": 2016,
    "remotePoster": "https://example.test/arrival.jpg",
    "imdbId": "tt2543164",
    "tmdbId": 329865,
    "id": 0,
}

SONARR_RESULT = {
    "title": "The Expanse",
    "year": 2015,
    "images": [{"coverType": "poster", "remoteUrl": "https://example.test/expanse.jpg"}],
    "imdbId": "tt3230854",
    "tvdbId": 280619,
    "id": 42,
}


def _make_fake_session(*, status: int = 200, json_data=None, text_data: str = ""):
    calls: list[dict] = []

    class _RespCM:
        def __init__(self, method: str, url: str, kwargs: dict) -> None:
            calls.append({"method": method, "url": url, **kwargs})
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def text(self) -> str:
            return text_data

        async def json(self):
            return json_data

    session = SimpleNamespace(
        request=lambda method, url, **kwargs: _RespCM(method, url, kwargs),
    )
    return session, calls


def _make_media_bot(
    *,
    log_channel_id: int | None = None,
    channels: dict[int, object] | None = None,
    radarr_hidden: frozenset[str] = frozenset(),
    sonarr_hidden: frozenset[str] = frozenset(),
    sonarr_url: str | None = None,
    sonarr_api_key: str | None = None,
):
    channels = channels or {}

    class _SessionCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *exc):
            return False

    class _Sessions:
        def __call__(self):
            return _SessionCM()

        def begin(self):
            return _SessionCM()

    settings = SimpleNamespace(
        media_owner_id=100,
        bot_owner_ids=frozenset({200}),
        media_log_channel_id=log_channel_id,
        radarr_url="http://radarr.test",
        radarr_api_key="key",
        radarr_quality_profile_id=1,
        radarr_root_folder="/movies",
        radarr_hidden_root_folders=radarr_hidden,
        sonarr_url=sonarr_url,
        sonarr_api_key=sonarr_api_key,
        sonarr_quality_profile_id=1,
        sonarr_root_folder="/tv",
        sonarr_hidden_root_folders=sonarr_hidden,
    )
    bot = SimpleNamespace(
        settings=settings,
        database=SimpleNamespace(sessions=_Sessions()),
        http_session=MagicMock(),
        get_channel=lambda cid: channels.get(cid),
        fetch_channel=AsyncMock(side_effect=lambda cid: channels[cid]),
    )
    return bot


def _make_interaction(
    *,
    user_id: int = 42,
    guild_id: int | None = 1,
    channel_id: int = 999,
):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, mention=f"<@{user_id}>"),
        guild_id=guild_id,
        channel_id=channel_id,
        response=SimpleNamespace(
            defer=AsyncMock(),
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def _make_request_row(
    req_id: str = "req-1",
    *,
    media_type: str = "movie",
    external_id: int = 77,
    tmdb_id: int | None = 329865,
    tvdb_id: int | None = None,
    title: str = "Arrival",
    year: int | None = 2016,
    requested_by: int = 42,
    created_at: datetime | None = None,
    channel_id: int = 999,
    guild_id: int = 1,
    status: str = "pending",
):
    return SimpleNamespace(
        id=req_id,
        guild_id=guild_id,
        channel_id=channel_id,
        requested_by=requested_by,
        media_type=media_type,
        external_id=external_id,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        title=title,
        year=year,
        created_at=created_at or datetime.now(UTC) - timedelta(hours=1),
        status=status,
    )


# --- Domain: lookup parsing & payloads ---------------------------------------


def test_parse_radarr_lookup_reads_the_expected_fields() -> None:
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    assert candidate.title == "Arrival"
    assert candidate.year == 2016
    assert candidate.poster_url == "https://example.test/arrival.jpg"
    assert candidate.imdb_id == "tt2543164"
    assert candidate.tmdb_id == 329865
    assert candidate.display_title == "Arrival (2016)"
    assert candidate.imdb_url == "https://www.imdb.com/title/tt2543164/"


def test_parse_radarr_lookup_id_zero_means_not_in_library() -> None:
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    assert candidate.already_in_library is False
    assert candidate.external_id == 0


def test_parse_sonarr_lookup_falls_back_to_images_list_for_poster() -> None:
    (candidate,) = parse_sonarr_lookup([SONARR_RESULT])
    assert candidate.poster_url == "https://example.test/expanse.jpg"
    assert candidate.tvdb_id == 280619
    assert candidate.already_in_library is True
    assert candidate.external_id == 42


def test_lookup_parsing_defaults_missing_has_file_and_statistics_to_none() -> None:
    (movie,) = parse_radarr_lookup([RADARR_RESULT])
    assert movie.has_file is None

    (movie_false,) = parse_radarr_lookup([{**RADARR_RESULT, "hasFile": False}])
    assert movie_false.has_file is False

    (series,) = parse_sonarr_lookup([SONARR_RESULT])
    assert series.episode_file_count is None
    assert series.episode_count is None

    (series_zero,) = parse_sonarr_lookup(
        [{**SONARR_RESULT, "statistics": {"episodeFileCount": 0, "episodeCount": 0}}]
    )
    assert series_zero.episode_file_count == 0
    assert series_zero.episode_count == 0


def test_candidate_with_no_poster_or_year_degrades_gracefully() -> None:
    (candidate,) = parse_radarr_lookup([{"title": "Untitled Project", "id": 0}])
    assert candidate.poster_url is None
    assert candidate.year is None
    assert candidate.display_title == "Untitled Project"
    assert candidate.imdb_url is None


def test_build_radarr_add_payload_requests_a_search() -> None:
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    payload = build_radarr_add_payload(candidate, quality_profile_id=4, root_folder="/movies")
    assert payload["tmdbId"] == 329865
    assert payload["qualityProfileId"] == 4
    assert payload["rootFolderPath"] == "/movies"
    assert payload["monitored"] is True
    assert payload["addOptions"] == {"searchForMovie": True}


def test_build_sonarr_add_payload_monitors_and_searches_every_season() -> None:
    (candidate,) = parse_sonarr_lookup([SONARR_RESULT])
    payload = build_sonarr_add_payload(candidate, quality_profile_id=7, root_folder="/tv")
    assert payload["tvdbId"] == 280619
    assert payload["qualityProfileId"] == 7
    assert payload["rootFolderPath"] == "/tv"
    assert payload["addOptions"] == {"monitor": "all", "searchForMissingEpisodes": True}


def test_movie_is_downloaded_reads_has_file() -> None:
    assert movie_is_downloaded({"hasFile": True}) is True
    assert movie_is_downloaded({"hasFile": False}) is False
    assert movie_is_downloaded({}) is False


def test_series_is_downloaded_requires_every_monitored_episode() -> None:
    complete = {"statistics": {"episodeCount": 10, "episodeFileCount": 10}}
    partial = {"statistics": {"episodeCount": 10, "episodeFileCount": 4}}
    assert series_is_downloaded(complete) is True
    assert series_is_downloaded(partial) is False


def test_series_is_downloaded_is_false_when_metadata_has_not_populated_yet() -> None:
    assert series_is_downloaded({"statistics": {"episodeCount": 0, "episodeFileCount": 0}}) is False
    assert series_is_downloaded({}) is False


# --- Domain: hidden-folder privacy (fail-closed) -----------------------------


def test_filter_hidden_root_folders_drops_matching_candidate() -> None:
    (public,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 1, "rootFolderPath": "/opt/plextnas/Movies"}]
    )
    (private,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "rootFolderPath": "/opt/plextnas/Movies_Private"}]
    )
    kept = filter_hidden_root_folders(
        [public, private], frozenset({"/opt/plextnas/Movies_Private"})
    )
    assert kept == [public]


def test_filter_hidden_root_folders_drops_path_only_without_root_folder() -> None:
    (private,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "path": "/opt/plextnas/Movies_Private/Secret (2024)"}]
    )
    assert private.root_folder_path is None
    kept = filter_hidden_root_folders([private], frozenset({"/opt/plextnas/Movies_Private"}))
    assert kept == []


def test_filter_hidden_root_folders_respects_segment_boundary() -> None:
    (public_sibling,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 3, "path": "/opt/plextnas/Movies_Private2/Public (2024)"}]
    )
    kept = filter_hidden_root_folders([public_sibling], frozenset({"/opt/plextnas/Movies_Private"}))
    assert kept == [public_sibling]


def test_filter_hidden_root_folders_fails_closed_for_in_library_without_paths() -> None:
    (in_library_unknown,) = parse_radarr_lookup([{**RADARR_RESULT, "id": 99}])
    assert in_library_unknown.external_id == 99
    assert in_library_unknown.path is None
    assert in_library_unknown.root_folder_path is None
    kept = filter_hidden_root_folders(
        [in_library_unknown], frozenset({"/opt/plextnas/Movies_Private"})
    )
    assert kept == []


def test_filter_hidden_root_folders_ignores_trailing_slash_and_case() -> None:
    (private,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "rootFolderPath": "/opt/plextnas/Movies_Private/"}]
    )
    kept = filter_hidden_root_folders([private], frozenset({"/OPT/plextnas/movies_private"}))
    assert kept == []


def test_filter_hidden_root_folders_keeps_not_yet_added_candidate() -> None:
    (candidate,) = parse_radarr_lookup([{**RADARR_RESULT, "id": 0}])
    assert candidate.root_folder_path is None
    assert candidate.path is None
    kept = filter_hidden_root_folders([candidate], frozenset({"/opt/plextnas/Movies_Private"}))
    assert kept == [candidate]


def test_filter_hidden_root_folders_empty_set_is_a_no_op() -> None:
    (candidate,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "rootFolderPath": "/opt/plextnas/Movies_Private"}]
    )
    assert filter_hidden_root_folders([candidate], frozenset()) == [candidate]


def test_record_is_in_hidden_folder_checks_path_root_and_fails_closed() -> None:
    hidden = frozenset({"/opt/plextnas/Movies_Private"})
    assert record_is_in_hidden_folder({}, hidden) is True
    assert record_is_in_hidden_folder({"path": "", "rootFolderPath": "  "}, hidden) is True
    assert (
        record_is_in_hidden_folder(
            {"path": "/opt/plextnas/Movies_Private/Secret (2024)"},
            hidden,
        )
        is True
    )
    assert (
        record_is_in_hidden_folder(
            {"rootFolderPath": "/opt/plextnas/Movies_Private/"},
            hidden,
        )
        is True
    )
    assert (
        record_is_in_hidden_folder(
            {"path": "/opt/plextnas/Movies_Private2/Public (2024)"},
            hidden,
        )
        is False
    )
    assert record_is_in_hidden_folder({}, frozenset()) is False


# --- Domain: command matching & completion -----------------------------------


def test_has_active_search_command_matches_movie_and_series_variants() -> None:
    assert has_active_search_command(
        [{"name": "MoviesSearch", "status": "started", "body": {"movieIds": [10, 20]}}],
        media_type="movie",
        external_id=20,
    )
    assert has_active_search_command(
        [{"name": "RefreshMovie", "status": "queued", "body": {"movieIds": [7]}}],
        media_type="movie",
        external_id=7,
    )
    assert has_active_search_command(
        [{"name": "RefreshSeries", "status": "started", "body": {"seriesIds": [42]}}],
        media_type="tv",
        external_id=42,
    )
    for name in ("MissingEpisodeSearch", "SeriesSearch", "SeasonSearch"):
        assert has_active_search_command(
            [{"name": name, "status": "queued", "body": {"seriesId": 42}}],
            media_type="tv",
            external_id=42,
        )
    # EpisodeSearch must not match whole-series status.
    assert not has_active_search_command(
        [{"name": "EpisodeSearch", "status": "started", "body": {"seriesId": 42}}],
        media_type="tv",
        external_id=42,
    )


def test_has_completed_search_command_ignores_refresh_and_honors_since_window() -> None:
    now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)

    # Refresh commands do NOT count as completed searches.
    assert not has_completed_search_command(
        [
            {
                "name": "RefreshMovie",
                "status": "completed",
                "body": {"movieIds": [1]},
                "queued": now.isoformat(),
            }
        ],
        media_type="movie",
        external_id=1,
        since=now,
    )
    assert not has_completed_search_command(
        [
            {
                "name": "RefreshSeries",
                "status": "completed",
                "body": {"seriesIds": [2]},
                "queued": now.isoformat(),
            }
        ],
        media_type="tv",
        external_id=2,
        since=now,
    )

    # Minor clock skew (20s before `since`) is accepted.
    assert has_completed_search_command(
        [
            {
                "name": "MoviesSearch",
                "status": "completed",
                "body": {"movieIds": [1]},
                "queued": (now - timedelta(seconds=20)).isoformat(),
            }
        ],
        media_type="movie",
        external_id=1,
        since=now,
    )

    # Stale completed command (2 minutes before `since`) is ignored.
    assert not has_completed_search_command(
        [
            {
                "name": "MoviesSearch",
                "status": "completed",
                "body": {"movieIds": [1]},
                "queued": (now - timedelta(minutes=2)).isoformat(),
            }
        ],
        media_type="movie",
        external_id=1,
        since=now,
    )

    # Failed search command must NOT count as completed.
    assert not has_completed_search_command(
        [
            {
                "name": "MoviesSearch",
                "status": "failed",
                "body": {"movieIds": [1]},
                "queued": now.isoformat(),
            }
        ],
        media_type="movie",
        external_id=1,
        since=now,
    )


# --- Domain: queue aggregation & time formatting -----------------------------


def test_format_time_left_handles_missing_zero_and_valid_strings() -> None:
    assert format_time_left(None) is None
    assert format_time_left("") is None
    assert format_time_left("00:00:00") is None
    assert format_time_left("00:00:25") == "<1m"
    assert format_time_left("01:20:00") == "1h 20m"
    assert format_time_left("2.03:00:00") == "2d 3h"


def test_queue_aggregation_live_sonarr_v4_states() -> None:
    stalled = resolve_series_status(
        {"id": 1, "statistics": {"episodeCount": 10, "episodeFileCount": 0}},
        queue_records=[
            {
                "seriesId": 1,
                "status": "warning",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
            }
        ],
    )
    assert stalled.state is MediaState.STALLED

    importing = resolve_series_status(
        {"id": 1, "statistics": {"episodeCount": 10, "episodeFileCount": 0}},
        queue_records=[
            {
                "seriesId": 1,
                "status": "completed",
                "trackedDownloadStatus": "warning",
                "trackedDownloadState": "importPending",
            }
        ],
    )
    assert importing.state is MediaState.IMPORT_PENDING

    queued_zero = resolve_series_status(
        {"id": 1, "statistics": {"episodeCount": 10, "episodeFileCount": 0}},
        queue_records=[
            {
                "seriesId": 1,
                "status": "queued",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
                "size": 0,
                "sizeleft": 0,
            }
        ],
    )
    assert queued_zero.state is MediaState.QUEUED
    assert queued_zero.progress_percent is None

    for q_status in ("delay", "downloadClientUnavailable"):
        res = resolve_movie_status(
            {"id": 1, "hasFile": False},
            queue_records=[{"movieId": 1, "status": q_status}],
        )
        assert res.state is MediaState.QUEUED


def test_queue_downloading_wins_over_stalled_and_dedups_season_pack() -> None:
    status = resolve_series_status(
        {"id": 10, "statistics": {"episodeCount": 10, "episodeFileCount": 0}},
        queue_records=[
            {
                "seriesId": 10,
                "downloadId": "stalled-1",
                "status": "warning",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
            },
            # 3 episode rows sharing one season-pack downloadId with identical pack size
            {
                "seriesId": 10,
                "downloadId": "pack-1",
                "status": "downloading",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
                "size": 1000,
                "sizeleft": 250,
                "timeleft": "01:20:00",
            },
            {
                "seriesId": 10,
                "downloadId": "pack-1",
                "status": "downloading",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
                "size": 1000,
                "sizeleft": 250,
                "timeleft": "01:20:00",
            },
            {
                "seriesId": 10,
                "downloadId": "pack-1",
                "status": "downloading",
                "trackedDownloadStatus": "ok",
                "trackedDownloadState": "downloading",
                "size": 1000,
                "sizeleft": 250,
                "timeleft": "01:20:00",
            },
        ],
    )
    assert status.state is MediaState.DOWNLOADING
    assert status.progress_percent == 75.0
    assert status.time_left == "1h 20m"
    assert status.queue_count == 2


def test_queue_downloading_with_zero_size_and_missing_timeleft_does_not_divide_by_zero() -> None:
    status = resolve_movie_status(
        {"id": 5, "hasFile": False},
        queue_records=[
            {
                "movieId": 5,
                "status": "downloading",
                "size": 0,
                "sizeleft": 0,
            }
        ],
    )
    assert status.state is MediaState.DOWNLOADING
    assert status.progress_percent is None
    assert status.time_left is None


# --- Domain: status resolution & id matching ---------------------------------


def test_resolve_movie_status_all_branches() -> None:
    # IN_LIBRARY wins even when unmonitored
    assert resolve_movie_status({"id": 1, "hasFile": True, "monitored": False}).state is (
        MediaState.IN_LIBRARY
    )
    # recent_grab -> QUEUED
    assert resolve_movie_status({"id": 1, "hasFile": False}, recent_grab=True).state is (
        MediaState.QUEUED
    )
    # active command -> SEARCHING
    assert (
        resolve_movie_status(
            {"id": 1, "hasFile": False},
            commands=[{"name": "MoviesSearch", "status": "started", "body": {"movieIds": [1]}}],
        ).state
        is MediaState.SEARCHING
    )
    # unmonitored -> NOT_MONITORED
    assert resolve_movie_status({"id": 1, "hasFile": False, "monitored": False}).state is (
        MediaState.NOT_MONITORED
    )
    # unreleased -> UNRELEASED with release_status preserved
    unreleased = resolve_movie_status(
        {"id": 1, "hasFile": False, "monitored": True, "isAvailable": False, "status": "inCinemas"}
    )
    assert unreleased.state is MediaState.UNRELEASED
    assert unreleased.release_status == "inCinemas"
    assert "in cinemas" in format_search_status(unreleased, "movie").lower()
    assert "not released yet" in format_search_status(unreleased, "movie").lower()
    # fallback -> NOT_FOUND
    assert (
        resolve_movie_status(
            {"id": 1, "hasFile": False, "monitored": True, "isAvailable": True}
        ).state
        is MediaState.NOT_FOUND
    )
    # inCinemas + isAvailable=True -> NOT_FOUND with "in cinemas" hint
    in_cinemas_missing = resolve_movie_status(
        {"id": 1, "hasFile": False, "monitored": True, "isAvailable": True, "status": "inCinemas"}
    )
    assert in_cinemas_missing.state is MediaState.NOT_FOUND
    assert in_cinemas_missing.release_status == "inCinemas"
    assert "in cinemas" in format_search_status(in_cinemas_missing, "movie").lower()
    assert "in cinemas" in format_request_status(in_cinemas_missing, "movie").lower()


def test_resolve_series_status_all_branches() -> None:
    in_lib = resolve_series_status(
        {"id": 1, "statistics": {"episodeCount": 10, "episodeFileCount": 10}}
    )
    assert in_lib.state is MediaState.IN_LIBRARY
    assert "all monitored aired episodes (10/10)" in format_search_status(in_lib, "tv")

    partial_record = {"id": 1, "statistics": {"episodeCount": 10, "episodeFileCount": 4}}
    partial_dl = resolve_series_status(
        partial_record,
        queue_records=[{"seriesId": 1, "status": "downloading", "size": 100, "sizeleft": 50}],
    )
    assert partial_dl.state is MediaState.DOWNLOADING
    rendered_partial = format_search_status(partial_dl, "tv")
    assert "Partially in the library" in rendered_partial
    assert "4/10 episodes" in rendered_partial
    assert "50%" in rendered_partial

    partial_search = resolve_series_status(
        partial_record,
        commands=[{"name": "SeriesSearch", "status": "queued", "body": {"seriesId": 1}}],
    )
    assert partial_search.state is MediaState.SEARCHING
    assert (partial_search.episode_file_count, partial_search.episode_count) == (4, 10)

    partial_stalled = resolve_series_status(
        partial_record,
        queue_records=[{"seriesId": 1, "status": "warning"}],
    )
    assert partial_stalled.state is MediaState.STALLED

    partial_not_found = resolve_series_status(partial_record)
    assert partial_not_found.state is MediaState.NOT_FOUND

    assert (
        resolve_series_status(
            {"id": 1, "monitored": False, "statistics": {"episodeCount": 5, "episodeFileCount": 0}}
        ).state
        is MediaState.NOT_MONITORED
    )

    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "upcoming",
                "statistics": {"episodeCount": 0, "episodeFileCount": 0},
            }
        ).state
        is MediaState.UNRELEASED
    )

    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "statistics": {"episodeCount": 0, "episodeFileCount": 0},
            },
            refresh_finished=True,
        ).state
        is MediaState.UNRELEASED
    )

    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "statistics": {"episodeCount": 0, "episodeFileCount": 0},
            },
            refresh_finished=False,
        ).state
        is MediaState.SEARCHING
    )

    # episodeCount=0 with totalEpisodeCount>0 and ended status -> NOT_MONITORED
    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "ended",
                "statistics": {
                    "episodeCount": 0,
                    "totalEpisodeCount": 12,
                    "episodeFileCount": 0,
                },
            },
            refresh_finished=True,
        ).state
        is MediaState.NOT_MONITORED
    )


def test_resolve_series_status_zero_monitored_episodes_edge_cases() -> None:
    # Monitored continuing series with future episodes (nextAiring) -> UNRELEASED
    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "nextAiring": "2027-01-15T00:00:00Z",
                "statistics": {
                    "episodeCount": 0,
                    "totalEpisodeCount": 8,
                    "episodeFileCount": 0,
                },
            },
            refresh_finished=True,
        ).state
        is MediaState.UNRELEASED
    )

    # Monitored continuing series with unaired/TBD episodes and no previousAiring -> UNRELEASED
    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "statistics": {
                    "episodeCount": 0,
                    "totalEpisodeCount": 8,
                    "episodeFileCount": 0,
                },
            },
            refresh_finished=True,
        ).state
        is MediaState.UNRELEASED
    )

    # Monitored continuing series where episodes already aired (previousAiring) -> NOT_MONITORED
    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "previousAiring": "2025-01-15T00:00:00Z",
                "statistics": {
                    "episodeCount": 0,
                    "totalEpisodeCount": 12,
                    "episodeFileCount": 0,
                },
            },
            refresh_finished=True,
        ).state
        is MediaState.NOT_MONITORED
    )

    # All regular seasons (seasonNumber > 0) unmonitored -> NOT_MONITORED
    # even if Specials (season 0) is monitored or nextAiring is set
    assert (
        resolve_series_status(
            {
                "id": 1,
                "monitored": True,
                "status": "continuing",
                "nextAiring": "2027-01-15T00:00:00Z",
                "seasons": [
                    {"seasonNumber": 0, "monitored": True},
                    {"seasonNumber": 1, "monitored": False},
                    {"seasonNumber": 2, "monitored": False},
                ],
                "statistics": {
                    "episodeCount": 0,
                    "totalEpisodeCount": 12,
                    "episodeFileCount": 0,
                },
            },
            refresh_finished=True,
        ).state
        is MediaState.NOT_MONITORED
    )


def test_record_matches_request_ids_catches_rebuilt_db_mismatch() -> None:
    assert record_matches_request_ids(
        {"tmdbId": 329865}, media_type="movie", tmdb_id=329865, tvdb_id=None
    )
    assert not record_matches_request_ids(
        {"tmdbId": 999999}, media_type="movie", tmdb_id=329865, tvdb_id=None
    )
    assert not record_matches_request_ids({}, media_type="movie", tmdb_id=329865, tvdb_id=None)
    assert not record_matches_request_ids(
        {"tmdbId": None}, media_type="movie", tmdb_id=329865, tvdb_id=None
    )
    assert record_matches_request_ids(
        {"tmdbId": 999999}, media_type="movie", tmdb_id=None, tvdb_id=None
    )
    assert record_matches_request_ids(
        {"tvdbId": 280619}, media_type="tv", tmdb_id=None, tvdb_id=280619
    )
    assert not record_matches_request_ids(
        {"tvdbId": 111111}, media_type="tv", tmdb_id=None, tvdb_id=280619
    )
    assert not record_matches_request_ids({}, media_type="tv", tmdb_id=None, tvdb_id=280619)
    assert not record_matches_request_ids(
        {"tvdbId": None}, media_type="tv", tmdb_id=None, tvdb_id=280619
    )
    assert record_matches_request_ids(
        {"tvdbId": 111111}, media_type="tv", tmdb_id=None, tvdb_id=None
    )


# --- Domain: formatters & privacy --------------------------------------------


def test_escape_markdown_escapes_all_discord_metacharacters() -> None:
    raw = r"\*_~`|[]"
    escaped = escape_markdown(raw)
    assert escaped == r"\\\*\_\~\`\|\[\]"


def test_format_request_row_privacy_and_owner_attribution() -> None:
    from shadow_bot.domain.media import MediaStatusInfo, RequestRow

    created = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
    public_row = RequestRow(
        title="Arrival",
        year=2016,
        media_type="movie",
        status=MediaStatusInfo(state=MediaState.DOWNLOADING, progress_percent=50.0),
        created_at=created,
        requester_id=None,
        requester_name=None,
    )
    rendered_public = format_request_row(public_row)
    assert "requested by" not in rendered_public
    assert "<@" not in rendered_public
    assert "alice" not in rendered_public

    owner_row = RequestRow(
        title="Arrival",
        year=2016,
        media_type="movie",
        status=MediaStatusInfo(state=MediaState.DOWNLOADING, progress_percent=50.0),
        created_at=created,
        requester_id=42,
        requester_name="alice",
    )
    rendered_owner = format_request_row(owner_row)
    assert "<@42>" in rendered_owner
    assert "(alice)" in rendered_owner


# --- Services: ArrClient errors, timeouts, and endpoints ---------------------


@pytest.mark.asyncio
async def test_arr_client_http_error_mapping() -> None:
    session_404, _ = _make_fake_session(status=404, text_data="not found")
    with pytest.raises(ArrNotFoundError):
        await ArrClient(session_404, base_url="http://arr", api_key="k").get("/api/v3/movie/1")

    session_400, _ = _make_fake_session(status=400, text_data="already exists secret")
    with pytest.raises(ArrBadRequestError) as exc_info:
        await ArrClient(session_400, base_url="http://arr", api_key="k").post("/api/v3/movie", {})
    assert "already exists secret" in exc_info.value.body

    session_500, _ = _make_fake_session(status=500, text_data="boom")
    with pytest.raises(ArrError) as exc_500:
        await ArrClient(session_500, base_url="http://arr", api_key="k").get("/api/v3/movie/1")
    assert not isinstance(exc_500.value, (ArrNotFoundError, ArrBadRequestError))


@pytest.mark.asyncio
async def test_radarr_and_sonarr_timeouts_and_endpoints() -> None:
    session, calls = _make_fake_session(status=200, json_data=[])
    radarr = RadarrClient(session, base_url="http://radarr.test", api_key="k")
    (movie_cand,) = parse_radarr_lookup([RADARR_RESULT])

    await radarr.search("Arrival")
    assert calls[-1]["url"].endswith("/api/v3/movie/lookup")
    assert calls[-1]["timeout"].total == LOOKUP_TIMEOUT

    await radarr.add(movie_cand, quality_profile_id=1, root_folder="/movies")
    assert calls[-1]["url"].endswith("/api/v3/movie")
    assert calls[-1]["timeout"].total == ADD_TIMEOUT

    await radarr.get_queue(movie_id=77)
    assert calls[-1]["url"].endswith("/api/v3/queue/details")
    assert calls[-1]["params"] == {"movieId": 77}

    await radarr.get_grabbed_history(77)
    assert calls[-1]["url"].endswith("/api/v3/history/movie")
    assert calls[-1]["params"] == {"movieId": 77, "eventType": "grabbed"}

    sonarr = SonarrClient(session, base_url="http://sonarr.test", api_key="k")
    (tv_cand,) = parse_sonarr_lookup([SONARR_RESULT])

    await sonarr.search("Expanse")
    assert calls[-1]["url"].endswith("/api/v3/series/lookup")
    assert calls[-1]["timeout"].total == LOOKUP_TIMEOUT

    await sonarr.add(tv_cand, quality_profile_id=1, root_folder="/tv")
    assert calls[-1]["url"].endswith("/api/v3/series")
    assert calls[-1]["timeout"].total == ADD_TIMEOUT

    await sonarr.get_queue(series_id=42)
    assert calls[-1]["url"].endswith("/api/v3/queue/details")
    assert calls[-1]["params"] == {"seriesId": 42}

    await sonarr.get_grabbed_history(42)
    assert calls[-1]["url"].endswith("/api/v3/history/series")
    assert calls[-1]["params"] == {"seriesId": 42, "eventType": "grabbed"}


# --- Cog: registration & guild-only -----------------------------------------


def test_media_cog_registers_channel_subgroup_under_media() -> None:
    cog = MediaCog(None)  # type: ignore[arg-type]
    top_level = {cmd.name: cmd for cmd in cog.get_app_commands()}
    assert "channel" not in top_level
    assert "media" in top_level
    media_subcommands = {cmd.name: cmd for cmd in top_level["media"].commands}
    assert {"allow", "revoke", "list", "requests", "channel"} <= set(media_subcommands)
    channel_subcommands = {cmd.name for cmd in media_subcommands["channel"].commands}
    assert channel_subcommands == {"set", "clear", "show"}
    assert top_level["request_movie"].guild_only is True
    assert top_level["request_tv"].guild_only is True
    assert top_level["report_issue"].guild_only is True


# --- Cog: _search enrichment & UI --------------------------------------------


@pytest.mark.asyncio
async def test_search_enriches_live_statuses_and_enables_only_not_in_library() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()

    candidates = parse_radarr_lookup(
        [
            {**RADARR_RESULT, "title": "New Movie", "id": 0, "tmdbId": 1},
            {**RADARR_RESULT, "title": "Done Movie", "id": 10, "tmdbId": 2},
            {**RADARR_RESULT, "title": "Downloading Movie", "id": 20, "tmdbId": 3},
            {**RADARR_RESULT, "title": "Missing Movie", "id": 30, "tmdbId": 4},
        ]
    )
    records = {
        10: {"id": 10, "hasFile": True},
        20: {"id": 20, "hasFile": False},
        30: {"id": 30, "hasFile": False, "monitored": True, "isAvailable": True},
    }
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(
            return_value=[{"movieId": 20, "status": "downloading", "size": 100, "sizeleft": 40}]
        ),
        get_movie=AsyncMock(side_effect=lambda mid: records[mid]),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(interaction, "Movie", media_type="movie")

    kwargs = interaction.followup.send.await_args.kwargs
    view = kwargs["view"]
    embeds = kwargs["embeds"]
    assert isinstance(view, ResultView)
    enabled_flags = [not item.disabled for item in view.children]
    assert enabled_flags == [True, False, False, False]
    assert "Not in the library" in embeds[0].description
    assert "In the library" in embeds[1].description
    assert "downloading" in embeds[2].description.lower()
    assert "not found yet" in embeds[3].description.lower()


@pytest.mark.asyncio
async def test_search_degrades_to_unavailable_on_by_id_failure() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    candidates = parse_radarr_lookup([{**RADARR_RESULT, "id": 10, "rootFolderPath": "/movies"}])
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=ArrError("boom")),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(interaction, "Arrival", media_type="movie")

    embed = interaction.followup.send.await_args.kwargs["embeds"][0]
    assert "in the library" in embed.description.lower()
    assert "status unavailable" in embed.description.lower()


@pytest.mark.asyncio
async def test_search_drops_hidden_titles_on_lookup_and_post_enrichment() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()

    candidates = parse_radarr_lookup(
        [
            # Dropped on lookup (path only)
            {
                **RADARR_RESULT,
                "title": "Hidden Lookup",
                "id": 1,
                "path": "/opt/plextnas/Movies_Private/Hidden Lookup (2016)",
            },
            # Passes lookup via public rootFolderPath, dropped post-enrichment
            {
                **RADARR_RESULT,
                "title": "Hidden Record",
                "id": 2,
                "rootFolderPath": "/opt/plextnas/Movies",
            },
            {
                **RADARR_RESULT,
                "title": "Visible",
                "id": 0,
            },
        ]
    )
    records = {
        2: {"id": 2, "path": "/opt/plextnas/Movies_Private/Hidden Record (2016)"},
    }
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=lambda mid: records[mid]),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(interaction, "Test", media_type="movie")

    embeds = interaction.followup.send.await_args.kwargs["embeds"]
    assert [e.title for e in embeds] == ["Visible (2016)"]


@pytest.mark.asyncio
async def test_search_dm_guard_refuses_without_calling_arr() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction(guild_id=None)
    radarr_mock = MagicMock()
    with patch.object(cog, "_radarr", radarr_mock):
        await cog._search(interaction, "Arrival", media_type="movie")

    assert "inside a server" in interaction.response.send_message.await_args.args[0]
    radarr_mock.assert_not_called()


# --- Cog: handle_selection & inline follow-up --------------------------------


@pytest.mark.asyncio
async def test_handle_selection_dm_guard_refuses_before_add() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction(guild_id=None)
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    radarr_mock = MagicMock()
    with patch.object(cog, "_radarr", radarr_mock):
        await cog.handle_selection(interaction, candidate, "movie")

    assert "inside a server" in interaction.response.send_message.await_args.args[0]
    radarr_mock.assert_not_called()


@pytest.mark.asyncio
async def test_handle_selection_posts_to_media_channel_and_dedups_log_channel() -> None:
    shared_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(log_channel_id=500, channels={500: shared_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    events: list[str] = []

    async def _send_msg(*args, **kwargs):
        events.append("send_message")

    async def _add(*args, **kwargs):
        events.append("client_add")
        return {"id": 77}

    interaction = _make_interaction()
    interaction.response.send_message = AsyncMock(side_effect=_send_msg)
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    fake_radarr = SimpleNamespace(
        add=AsyncMock(side_effect=_add),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(
            return_value=[{"movieId": 77, "status": "downloading", "size": 100, "sizeleft": 50}]
        ),
        get_movie=AsyncMock(return_value={"id": 77, "hasFile": False}),
    )

    audit_mock = AsyncMock()
    with (
        patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0,)),
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", audit_mock),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.handle_selection(interaction, candidate, "movie")

    assert events == ["send_message", "client_add"]
    assert "Making the request" in interaction.response.send_message.await_args.args[0]
    assert shared_channel.send.await_count == 1
    assert "Arrival (2016)" in shared_channel.send.await_args.args[0]
    assert shared_channel.send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    final_content = interaction.edit_original_response.await_args.kwargs["content"]
    assert "<#500>" in final_content
    assert "Downloading" in final_content
    assert audit_mock.await_count == 1
    assert audit_mock.await_args.kwargs["event_type"] == "media_requested"
    assert audit_mock.await_args.kwargs["actor_user_id"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_snippet"),
    [
        ("unreleased", "Not released yet"),
        ("grabbed", "found a release and queued it"),
        ("not_found", "no matching release was found"),
        ("still_searching", "still searching indexers"),
    ],
)
async def test_followup_request_status_outcomes(case: str, expected_snippet: str) -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    requested_at = datetime.now(UTC)

    completed_cmd = [
        {
            "name": "MoviesSearch",
            "status": "completed",
            "body": {"movieIds": [77]},
            "queued": requested_at.isoformat(),
        }
    ]
    if case == "unreleased":
        commands = []
        record = {"id": 77, "hasFile": False, "monitored": True, "isAvailable": False}
        history = []
    elif case == "grabbed":
        commands = completed_cmd
        record = {"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
        history = [{"eventType": "grabbed", "date": requested_at.isoformat()}]
    elif case == "not_found":
        commands = completed_cmd
        record = {"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
        history = []
    else:
        commands = [
            {
                "name": "MoviesSearch",
                "status": "started",
                "body": {"movieIds": [77]},
                "queued": requested_at.isoformat(),
            }
        ]
        record = {"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
        history = []

    fake_client = SimpleNamespace(
        get_commands=AsyncMock(return_value=commands),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(return_value=record),
        get_grabbed_history=AsyncMock(return_value=history),
    )

    with patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0, 0.0)):
        await cog._followup_request_status(
            interaction,
            client=fake_client,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )

    final_content = interaction.edit_original_response.await_args.kwargs["content"]
    assert expected_snippet in final_content


@pytest.mark.asyncio
async def test_handle_selection_400_non_hidden_vs_hidden() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    # Non-hidden existing title -> clean existing status without raw Arr error body
    interaction_pub = _make_interaction()
    fake_pub = SimpleNamespace(
        add=AsyncMock(side_effect=ArrBadRequestError("400", body="RAW_SECRET_ARR_BODY")),
        search=AsyncMock(
            return_value=parse_radarr_lookup(
                [{**RADARR_RESULT, "id": 15, "rootFolderPath": "/opt/plextnas/Movies"}]
            )
        ),
        get_movie=AsyncMock(
            return_value={"id": 15, "hasFile": True, "rootFolderPath": "/opt/plextnas/Movies"}
        ),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(return_value=[]),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_pub),
    ):
        await cog.handle_selection(interaction_pub, candidate, "movie")

    pub_msg = interaction_pub.edit_original_response.await_args.kwargs["content"]
    assert "already requested" in pub_msg
    assert "In the library" in pub_msg
    assert "RAW_SECRET_ARR_BODY" not in pub_msg

    # Hidden existing title -> generic failure message (never confirms existence)
    interaction_hid = _make_interaction()
    fake_hid = SimpleNamespace(
        add=AsyncMock(side_effect=ArrBadRequestError("400", body="RAW_SECRET_ARR_BODY")),
        search=AsyncMock(
            return_value=parse_radarr_lookup(
                [
                    {
                        **RADARR_RESULT,
                        "id": 16,
                        "path": "/opt/plextnas/Movies_Private/Arrival (2016)",
                    }
                ]
            )
        ),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_hid),
    ):
        await cog.handle_selection(interaction_hid, candidate, "movie")

    assert interaction_hid.edit_original_response.await_args.kwargs["content"] == (
        _GENERIC_ADD_FAILURE
    )


@pytest.mark.asyncio
async def test_search_omits_failed_record_read_when_hidden_folders_configured() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    candidates = parse_radarr_lookup([{**RADARR_RESULT, "id": 10, "rootFolderPath": "/movies"}])
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=ArrError("boom")),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(interaction, "Arrival", media_type="movie")

    assert "No results" in interaction.followup.send.await_args.args[0]
    assert "embeds" not in interaction.followup.send.await_args.kwargs


@pytest.mark.asyncio
async def test_search_degrades_non_downloaded_to_unavailable_on_queue_or_commands_failure() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    candidates = parse_radarr_lookup(
        [
            {**RADARR_RESULT, "title": "Downloaded", "id": 10, "tmdbId": 1},
            {**RADARR_RESULT, "title": "Missing", "id": 20, "tmdbId": 2},
        ]
    )
    records = {
        10: {"id": 10, "hasFile": True},
        20: {"id": 20, "hasFile": False, "monitored": True, "isAvailable": True},
    }
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        get_commands=AsyncMock(side_effect=ArrError("cmd down")),
        get_queue=AsyncMock(side_effect=ArrError("queue down")),
        get_movie=AsyncMock(side_effect=lambda mid: records[mid]),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(interaction, "Movie", media_type="movie")

    embeds = interaction.followup.send.await_args.kwargs["embeds"]
    assert "In the library" in embeds[0].description
    assert "status unavailable" in embeds[1].description.lower()
    assert "not found yet" not in embeds[1].description.lower()


@pytest.mark.asyncio
async def test_default_root_folder_skips_hidden_and_fails_when_all_hidden() -> None:
    session, _ = _make_fake_session(
        status=200,
        json_data=[
            {"path": "/opt/plextnas/Movies_Private"},
            {"path": "/opt/plextnas/Movies"},
        ],
    )
    client = ArrClient(session, base_url="http://radarr.test", api_key="k")
    selected = await client.default_root_folder(
        None, hidden_root_folders=frozenset({"/opt/plextnas/Movies_Private"})
    )
    assert selected == "/opt/plextnas/Movies"

    all_hidden_session, _ = _make_fake_session(
        status=200,
        json_data=[{"path": "/opt/plextnas/Movies_Private"}],
    )
    all_hidden_client = ArrClient(all_hidden_session, base_url="http://radarr.test", api_key="k")
    with pytest.raises(ArrError, match="non-hidden"):
        await all_hidden_client.default_root_folder(
            None, hidden_root_folders=frozenset({"/opt/plextnas/Movies_Private"})
        )


@pytest.mark.asyncio
async def test_handle_selection_timeout_shows_guidance_and_keeps_claimed() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(add=AsyncMock(side_effect=TimeoutError("timed out")))
    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await button.callback(interaction)

    assert interaction.edit_original_response.await_args.kwargs["content"] == _AMBIGUOUS_ADD_FAILURE
    assert button.disabled is True


@pytest.mark.asyncio
async def test_handle_selection_client_error_keeps_button_claimed() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(
        add=AsyncMock(side_effect=aiohttp.ClientConnectionError("reset by peer"))
    )
    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await button.callback(interaction)

    assert interaction.edit_original_response.await_args.kwargs["content"] == _AMBIGUOUS_ADD_FAILURE
    assert button.disabled is True


@pytest.mark.asyncio
async def test_handle_selection_auto_selects_non_hidden_root_folder() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    bot.settings.radarr_root_folder = None
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    session, _ = _make_fake_session(
        status=200,
        json_data=[
            {"path": "/opt/plextnas/Movies_Private"},
            {"path": "/opt/plextnas/Movies"},
        ],
    )
    radarr = RadarrClient(session, base_url="http://radarr.test", api_key="k")
    add_mock = AsyncMock(return_value={"id": 77, "rootFolderPath": "/opt/plextnas/Movies"})
    radarr.add = add_mock  # type: ignore[method-assign]

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=None)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", AsyncMock()),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
        patch.object(cog, "_radarr", return_value=radarr),
        patch.object(cog, "_followup_request_status", AsyncMock()),
    ):
        kept = await cog.handle_selection(interaction, candidate, "movie")

    assert kept is True
    assert add_mock.await_args.kwargs["root_folder"] == "/opt/plextnas/Movies"


@pytest.mark.asyncio
async def test_handle_selection_refuses_when_all_root_folders_hidden() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    bot.settings.radarr_root_folder = None
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    session, _ = _make_fake_session(
        status=200,
        json_data=[{"path": "/opt/plextnas/Movies_Private"}],
    )
    radarr = RadarrClient(session, base_url="http://radarr.test", api_key="k")
    add_mock = AsyncMock()
    radarr.add = add_mock  # type: ignore[method-assign]

    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=radarr),
    ):
        await button.callback(interaction)

    assert add_mock.await_count == 0
    assert button.disabled is False
    assert interaction.edit_original_response.await_args.kwargs["content"] == _GENERIC_ADD_FAILURE


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_field", ["root", "profile"])
async def test_handle_selection_timeout_during_pre_post_resolution_releases_claim(
    failing_field: str,
) -> None:
    bot = _make_media_bot()
    if failing_field == "root":
        bot.settings.radarr_root_folder = None
    else:
        bot.settings.radarr_quality_profile_id = None
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    fake_radarr = SimpleNamespace(
        default_root_folder=AsyncMock(side_effect=TimeoutError("root timeout")),
        default_quality_profile_id=AsyncMock(side_effect=TimeoutError("profile timeout")),
        add=AsyncMock(),
    )
    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await button.callback(interaction)

    assert fake_radarr.add.await_count == 0
    assert button.disabled is False
    assert interaction.edit_original_response.await_args.kwargs["content"] == _GENERIC_ADD_FAILURE


@pytest.mark.asyncio
async def test_search_binds_message_and_disables_button_via_followup_edit_message() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    search_interaction = _make_interaction()
    search_interaction.followup.send = AsyncMock(return_value=SimpleNamespace(id=123456))
    search_interaction.followup.edit_message = AsyncMock()

    candidates = parse_radarr_lookup([{**RADARR_RESULT, "id": 0}])
    fake_radarr = SimpleNamespace(
        search=AsyncMock(return_value=candidates),
        add=AsyncMock(return_value={"id": 77}),
    )

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog._search(search_interaction, "Arrival", media_type="movie")

    send_kwargs = search_interaction.followup.send.await_args.kwargs
    assert send_kwargs["wait"] is True
    view = send_kwargs["view"]
    button = view.children[0]

    button_interaction = _make_interaction()
    button_interaction.message = SimpleNamespace(edit=AsyncMock())

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=None)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", AsyncMock()),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
        patch.object(cog, "_followup_request_status", AsyncMock()),
    ):
        await button.callback(button_interaction)

    assert button.disabled is True
    search_interaction.followup.edit_message.assert_awaited_once_with(123456, view=view)
    button_interaction.message.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_selection_refuses_configured_hidden_root_folder() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/movies"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(add=AsyncMock())

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        kept = await cog.handle_selection(interaction, candidate, "movie")

    assert kept is False
    fake_radarr.add.assert_not_awaited()
    assert interaction.edit_original_response.await_args.kwargs["content"] == _GENERIC_ADD_FAILURE


@pytest.mark.asyncio
async def test_handle_selection_suppresses_broadcast_when_added_lands_in_hidden_folder() -> None:
    server_channel = SimpleNamespace(id=500, send=AsyncMock())
    log_channel = SimpleNamespace(id=600, send=AsyncMock())
    bot = _make_media_bot(
        log_channel_id=600,
        channels={500: server_channel, 600: log_channel},
        radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}),
    )
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(
        add=AsyncMock(
            return_value={
                "id": 77,
                "rootFolderPath": "/opt/plextnas/Movies_Private",
                "path": "/opt/plextnas/Movies_Private/Arrival (2016)",
            }
        ),
    )

    audit_mock = AsyncMock()
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", audit_mock),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=600),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
        patch.object(cog, "_followup_request_status", AsyncMock()) as followup_mock,
    ):
        kept = await cog.handle_selection(interaction, candidate, "movie")

    assert kept is True
    assert audit_mock.await_count == 0
    assert server_channel.send.await_count == 0
    assert log_channel.send.await_count == 0
    followup_mock.assert_not_awaited()
    assert "Arrival (2016)" in interaction.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_handle_selection_400_record_failure_fails_closed_when_hidden_configured() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(
        add=AsyncMock(side_effect=ArrBadRequestError("400", body="secret")),
        search=AsyncMock(
            return_value=parse_radarr_lookup(
                [{**RADARR_RESULT, "id": 15, "rootFolderPath": "/movies"}]
            )
        ),
        get_movie=AsyncMock(side_effect=ArrError("down")),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.handle_selection(interaction, candidate, "movie")

    assert interaction.edit_original_response.await_args.kwargs["content"] == _GENERIC_ADD_FAILURE


@pytest.mark.asyncio
async def test_result_button_allows_retry_after_transient_500() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    fake_radarr = SimpleNamespace(
        add=AsyncMock(side_effect=[ArrError("500"), {"id": 77}]),
        get_commands=AsyncMock(return_value=[]),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(return_value={"id": 77, "hasFile": False}),
    )
    first = _make_interaction()
    second = _make_interaction()
    with (
        patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0,)),
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=None)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", AsyncMock()),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await button.callback(first)
        assert button.disabled is False
        assert first.edit_original_response.await_args.kwargs["content"] == _GENERIC_ADD_FAILURE

        await button.callback(second)
        assert button.disabled is True
        assert fake_radarr.add.await_count == 2


@pytest.mark.asyncio
async def test_handle_selection_db_failure_after_add_edits_response_cleanly() -> None:
    server_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(channels={500: server_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    fake_radarr = SimpleNamespace(add=AsyncMock(return_value={"id": 77}))

    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch(
            "shadow_bot.cogs.media.media_db.create_request",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
        patch.object(cog, "_followup_request_status", AsyncMock()) as followup_mock,
    ):
        kept = await cog.handle_selection(interaction, candidate, "movie")

    assert kept is True
    assert interaction.edit_original_response.await_args.kwargs["content"] == _DB_RECORD_FAILURE
    server_channel.send.assert_not_awaited()
    followup_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_request_status_enforces_monotonic_deadline() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    requested_at = datetime.now(UTC)

    async def _slow_commands():
        await asyncio.sleep(0.15)
        return []

    async def _slow_queue(**_kwargs):
        await asyncio.sleep(0.15)
        return []

    async def _slow_movie(_mid):
        await asyncio.sleep(0.15)
        return {"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}

    fake_client = SimpleNamespace(
        get_commands=_slow_commands,
        get_queue=_slow_queue,
        get_movie=_slow_movie,
        get_grabbed_history=AsyncMock(return_value=[]),
    )

    start = time.monotonic()
    with (
        patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0, 0.0, 0.0)),
        patch("shadow_bot.cogs.media.FOLLOWUP_MAX_SECONDS", 0.2),
    ):
        await cog._followup_request_status(
            interaction,
            client=fake_client,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )
    elapsed = time.monotonic() - start
    assert elapsed < 0.6
    final_content = interaction.edit_original_response.await_args.kwargs["content"]
    assert "still searching indexers" in final_content


@pytest.mark.asyncio
async def test_followup_request_status_runs_all_four_polls_within_budget() -> None:
    assert len(FOLLOWUP_POLL_INTERVALS) == 4
    assert sum(FOLLOWUP_POLL_INTERVALS) + FOLLOWUP_EDIT_RESERVE_SECONDS < FOLLOWUP_MAX_SECONDS

    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    requested_at = datetime.now(UTC)

    clock = 100.0
    read_cost = 0.06  # 60ms per Arr read (180ms per poll, 720ms across 4 polls)

    def _monotonic() -> float:
        return clock

    def _arr_read(value):
        nonlocal clock
        clock += read_cost
        return value

    fake_client = SimpleNamespace(
        get_commands=AsyncMock(side_effect=lambda: _arr_read([])),
        get_queue=AsyncMock(side_effect=lambda **_kw: _arr_read([])),
        get_movie=AsyncMock(
            side_effect=lambda _mid: _arr_read(
                {"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
            )
        ),
        get_grabbed_history=AsyncMock(side_effect=lambda _mid: _arr_read([])),
    )

    recorded_sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        nonlocal clock
        recorded_sleeps.append(seconds)
        clock += seconds

    with (
        patch("shadow_bot.cogs.media.asyncio.sleep", side_effect=_fake_sleep),
        patch("shadow_bot.cogs.media.time.monotonic", side_effect=_monotonic),
    ):
        await cog._followup_request_status(
            interaction,
            client=fake_client,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )

    assert recorded_sleeps == list(FOLLOWUP_POLL_INTERVALS)
    assert fake_client.get_commands.await_count == 4
    assert clock - 100.0 <= FOLLOWUP_MAX_SECONDS


@pytest.mark.asyncio
async def test_arr_client_504_and_invalid_profile_response() -> None:
    session_504, _ = _make_fake_session(status=504, text_data="gateway timeout")
    with pytest.raises(ArrGatewayTimeoutError):
        await ArrClient(session_504, base_url="http://arr", api_key="k").post("/api/v3/movie", {})

    # 504 with undecodable body still raises ArrGatewayTimeoutError
    bad_resp = MagicMock()
    bad_resp.status = 504
    bad_resp.text = AsyncMock(side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"))
    bad_cm = MagicMock()
    bad_cm.__aenter__ = AsyncMock(return_value=bad_resp)
    bad_cm.__aexit__ = AsyncMock(return_value=False)
    bad_session = MagicMock()
    bad_session.request = MagicMock(return_value=bad_cm)
    with pytest.raises(ArrGatewayTimeoutError):
        await ArrClient(bad_session, base_url="http://arr", api_key="k").post("/api/v3/movie", {})

    for malformed in ([{"name": "HD-1080p"}], [{"id": 1.9}], [{"id": True}], [{"id": 0}]):
        session_bad_profile, _ = _make_fake_session(status=200, json_data=malformed)
        with pytest.raises(ArrError, match="Invalid quality profile"):
            await ArrClient(
                session_bad_profile, base_url="http://arr", api_key="k"
            ).default_quality_profile_id(None)


@pytest.mark.asyncio
async def test_handle_selection_504_keeps_claimed_and_bad_profile_releases_claim() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    # HTTP 504 on POST is ambiguous -> keep button claimed
    view_504 = ResultView(cog, [candidate], "movie")
    button_504 = view_504.children[0]
    interaction_504 = _make_interaction()
    fake_504 = SimpleNamespace(
        add=AsyncMock(side_effect=ArrGatewayTimeoutError("504 gateway timeout"))
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog, "_radarr", return_value=fake_504),
    ):
        await button_504.callback(interaction_504)
    assert button_504.disabled is True
    assert "interrupted" in interaction_504.edit_original_response.await_args.kwargs["content"]

    # Invalid profile response (missing 'id' -> KeyError / ArrError) before POST -> release claim
    bot_unset = _make_media_bot()
    bot_unset.settings.radarr_quality_profile_id = None
    cog_unset = MediaCog(bot_unset)  # type: ignore[arg-type]
    view_bad = ResultView(cog_unset, [candidate], "movie")
    button_bad = view_bad.children[0]
    interaction_bad = _make_interaction()
    fake_bad = SimpleNamespace(
        default_quality_profile_id=AsyncMock(side_effect=KeyError("id")),
        add=AsyncMock(),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch.object(cog_unset, "_radarr", return_value=fake_bad),
    ):
        await button_bad.callback(interaction_bad)
    assert fake_bad.add.await_count == 0
    assert button_bad.disabled is False
    assert view_bad._claimed_keys == set()
    assert view_bad._in_flight_keys == set()
    assert "failed to reach" in interaction_bad.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_followup_request_status_bounds_slow_arr_and_slow_edit() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction()

    async def _slow_edit(**_kwargs):
        await asyncio.sleep(0.5)

    interaction.edit_original_response = AsyncMock(side_effect=_slow_edit)
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    requested_at = datetime.now(UTC)

    async def _slow_arr(*_args, **_kwargs):
        await asyncio.sleep(0.5)
        return []

    fake_client = SimpleNamespace(
        get_commands=_slow_arr,
        get_queue=_slow_arr,
        get_movie=_slow_arr,
        get_grabbed_history=_slow_arr,
    )

    start = time.monotonic()
    with (
        patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0, 0.0, 0.0, 0.0)),
        patch("shadow_bot.cogs.media.FOLLOWUP_MAX_SECONDS", 0.2),
    ):
        await cog._followup_request_status(
            interaction,
            client=fake_client,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )
    elapsed = time.monotonic() - start
    assert elapsed < 0.45
    assert interaction.edit_original_response.await_count == 1


@pytest.mark.asyncio
async def test_followup_does_not_declare_not_found_on_failed_cmd_or_history_error() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    requested_at = datetime.now(UTC)

    # Case A: failed search command must NOT declare not found
    inter_failed_cmd = _make_interaction()
    client_failed_cmd = SimpleNamespace(
        get_commands=AsyncMock(
            return_value=[
                {
                    "name": "MoviesSearch",
                    "status": "failed",
                    "body": {"movieIds": [77]},
                    "queued": requested_at.isoformat(),
                }
            ]
        ),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(
            return_value={"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
        ),
        get_grabbed_history=AsyncMock(return_value=[]),
    )
    with patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0,)):
        await cog._followup_request_status(
            inter_failed_cmd,
            client=client_failed_cmd,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )
    msg_a = inter_failed_cmd.edit_original_response.await_args.kwargs["content"]
    assert "still searching indexers" in msg_a
    assert "no matching release" not in msg_a

    # Case B: completed command + get_grabbed_history error must NOT declare not found
    inter_hist_err = _make_interaction()
    client_hist_err = SimpleNamespace(
        get_commands=AsyncMock(
            return_value=[
                {
                    "name": "MoviesSearch",
                    "status": "completed",
                    "body": {"movieIds": [77]},
                    "queued": requested_at.isoformat(),
                }
            ]
        ),
        get_queue=AsyncMock(return_value=[]),
        get_movie=AsyncMock(
            return_value={"id": 77, "hasFile": False, "monitored": True, "isAvailable": True}
        ),
        get_grabbed_history=AsyncMock(side_effect=ArrError("history down")),
    )
    with patch("shadow_bot.cogs.media.FOLLOWUP_POLL_INTERVALS", (0.0,)):
        await cog._followup_request_status(
            inter_hist_err,
            client=client_hist_err,  # type: ignore[arg-type]
            candidate=candidate,
            media_type="movie",
            external_id=77,
            requested_at=requested_at,
            dest="this channel",
        )
    msg_b = inter_hist_err.edit_original_response.await_args.kwargs["content"]
    assert "still searching indexers" in msg_b
    assert "no matching release" not in msg_b


@pytest.mark.asyncio
async def test_result_button_double_click_is_ignored() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])
    view = ResultView(cog, [candidate], "movie")
    button = view.children[0]

    first = _make_interaction()
    second = _make_interaction()
    with patch.object(cog, "handle_selection", AsyncMock()) as handle_mock:
        await button.callback(first)
        await button.callback(second)

    assert handle_mock.await_count == 1
    assert "already being processed" in second.response.send_message.await_args.args[0]
    assert second.response.send_message.await_args.kwargs["ephemeral"] is True


# --- Cog: /media requests & pager --------------------------------------------


@pytest.mark.asyncio
async def test_media_requests_unauthorized_user_denied() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    interaction = _make_interaction(user_id=777)

    with patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=False)):
        await cog.requests_status.callback(cog, interaction)

    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "not on the list" in interaction.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_media_requests_scoped_to_db_and_hides_requester_for_non_owner() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req_visible = _make_request_row(
        "r1", external_id=10, tmdb_id=100, title="Dune", requested_by=42
    )
    req_hidden = _make_request_row(
        "r2", external_id=20, tmdb_id=200, title="Secret Film", requested_by=55
    )

    records = {
        10: {
            "id": 10,
            "tmdbId": 100,
            "hasFile": False,
            "path": "/opt/plextnas/Movies/Dune (2021)",
        },
        20: {
            "id": 20,
            "tmdbId": 200,
            "hasFile": False,
            "path": "/opt/plextnas/Movies_Private/Secret Film (2021)",
        },
    }
    # Queue contains an unrelated Radarr item NOT in media_requests — must never appear.
    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(
            return_value=[
                {"movieId": 10, "status": "downloading", "size": 100, "sizeleft": 20},
                {"movieId": 999, "title": "NotBotRequest", "status": "downloading"},
            ]
        ),
        get_commands=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=lambda mid: records[mid]),
        get_grabbed_history=AsyncMock(return_value=[]),
    )

    # Non-owner allowlisted viewer
    viewer_interaction = _make_interaction(user_id=88)
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch(
            "shadow_bot.cogs.media.media_db.pending_requests",
            AsyncMock(return_value=[req_visible, req_hidden]),
        ),
        patch(
            "shadow_bot.cogs.media.media_db.allowlist_usernames",
            AsyncMock(return_value={42: "alice", 55: "bob"}),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, viewer_interaction)

    kwargs = viewer_interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    desc = kwargs["embed"].description
    assert "Dune" in desc
    assert "Secret Film" not in desc
    assert "NotBotRequest" not in desc
    assert "999" not in desc
    assert "couldn't be checked" not in desc
    assert "alice" not in desc
    assert "<@42>" not in desc
    assert "42" not in desc

    # Owner viewer sees requester attribution
    owner_interaction = _make_interaction(user_id=100)
    with (
        patch(
            "shadow_bot.cogs.media.media_db.pending_requests",
            AsyncMock(return_value=[req_visible, req_hidden]),
        ),
        patch(
            "shadow_bot.cogs.media.media_db.allowlist_usernames",
            AsyncMock(return_value={42: "alice", 55: "bob"}),
        ),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, owner_interaction)

    owner_desc = owner_interaction.followup.send.await_args.kwargs["embed"].description
    assert "Dune" in owner_desc
    assert "Secret Film" not in owner_desc
    assert "requested by <@42> (alice)" in owner_desc


@pytest.mark.asyncio
async def test_media_requests_fails_closed_when_arr_unreachable_with_hidden_folders() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req = _make_request_row("r1", external_id=10, title="MaybeSecret")
    fake_radarr = SimpleNamespace(get_queue=AsyncMock(side_effect=ArrError("down")))
    interaction = _make_interaction(user_id=100)

    with (
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=[req])),
        patch("shadow_bot.cogs.media.media_db.allowlist_usernames", AsyncMock(return_value={})),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, interaction)

    msg = interaction.followup.send.await_args.args[0]
    assert "MaybeSecret" not in msg
    assert "hidden" not in msg.lower()
    assert "1 pending request(s) couldn't be checked right now" in msg


@pytest.mark.asyncio
async def test_media_requests_renders_unavailable_when_commands_fail() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req = _make_request_row("r1", external_id=10, tmdb_id=100, title="Maybe Searching")

    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        get_commands=AsyncMock(side_effect=ArrError("commands down")),
        get_movie=AsyncMock(
            return_value={"id": 10, "tmdbId": 100, "hasFile": False, "monitored": True}
        ),
        get_grabbed_history=AsyncMock(return_value=[]),
    )
    interaction = _make_interaction(user_id=100)
    with (
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=[req])),
        patch("shadow_bot.cogs.media.media_db.allowlist_usernames", AsyncMock(return_value={})),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, interaction)

    desc = interaction.followup.send.await_args.kwargs["embed"].description
    assert "Status unavailable" in desc
    assert "Not found yet" not in desc


@pytest.mark.asyncio
async def test_media_requests_renders_unavailable_when_grab_history_fails_on_fresh_request() -> (
    None
):
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req = _make_request_row(
        "r1",
        external_id=10,
        tmdb_id=100,
        title="Fresh Request",
        created_at=datetime.now(UTC) - timedelta(seconds=10),
    )

    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        get_commands=AsyncMock(return_value=[]),
        get_movie=AsyncMock(
            return_value={
                "id": 10,
                "tmdbId": 100,
                "hasFile": False,
                "monitored": True,
                "isAvailable": True,
            }
        ),
        get_grabbed_history=AsyncMock(side_effect=ArrError("history down")),
    )
    interaction = _make_interaction(user_id=100)
    with (
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=[req])),
        patch("shadow_bot.cogs.media.media_db.allowlist_usernames", AsyncMock(return_value={})),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, interaction)

    desc = interaction.followup.send.await_args.kwargs["embed"].description
    assert "Status unavailable" in desc
    assert "Not found yet" not in desc


@pytest.mark.asyncio
async def test_media_requests_marks_404_and_id_mismatch_as_removed() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req_404 = _make_request_row("r1", external_id=10, tmdb_id=100, title="Gone Movie")
    req_mismatch = _make_request_row("r2", external_id=20, tmdb_id=200, title="Rebuilt Movie")

    async def _get_movie(mid: int):
        if mid == 10:
            raise ArrNotFoundError("404")
        return {"id": 20, "tmdbId": 99999, "hasFile": False}

    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        get_commands=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=_get_movie),
        get_grabbed_history=AsyncMock(return_value=[]),
    )
    interaction = _make_interaction(user_id=100)
    with (
        patch(
            "shadow_bot.cogs.media.media_db.pending_requests",
            AsyncMock(return_value=[req_404, req_mismatch]),
        ),
        patch("shadow_bot.cogs.media.media_db.allowlist_usernames", AsyncMock(return_value={})),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, interaction)

    desc = interaction.followup.send.await_args.kwargs["embed"].description
    assert desc.count("Removed from library") == 2


@pytest.mark.asyncio
async def test_media_requests_404_and_mismatch_fail_closed_with_hidden_folders() -> None:
    bot = _make_media_bot(radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}))
    cog = MediaCog(bot)  # type: ignore[arg-type]
    req_404 = _make_request_row("r1", external_id=10, tmdb_id=100, title="Gone Hidden?")
    req_mismatch = _make_request_row("r2", external_id=20, tmdb_id=200, title="Rebuilt Hidden?")

    async def _get_movie(mid: int):
        if mid == 10:
            raise ArrNotFoundError("404")
        return {"id": 20, "tmdbId": 99999, "path": "/movies/Other", "hasFile": False}

    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        get_commands=AsyncMock(return_value=[]),
        get_movie=AsyncMock(side_effect=_get_movie),
        get_grabbed_history=AsyncMock(return_value=[]),
    )
    interaction = _make_interaction(user_id=100)
    with (
        patch(
            "shadow_bot.cogs.media.media_db.pending_requests",
            AsyncMock(return_value=[req_404, req_mismatch]),
        ),
        patch("shadow_bot.cogs.media.media_db.allowlist_usernames", AsyncMock(return_value={})),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, interaction)

    msg = interaction.followup.send.await_args.args[0]
    assert "Gone Hidden?" not in msg
    assert "Rebuilt Hidden?" not in msg
    assert "Removed from library" not in msg
    assert "2 pending request(s) couldn't be checked right now" in msg


def test_requests_embed_pagination_preserves_all_11_long_titles() -> None:
    now = datetime.now(UTC)
    rows = [
        RequestRow(
            title=f"LongTitle-{i:02d}-" + ("*" * 100) + ("X" * 100),
            year=2025,
            media_type="movie",
            status=MediaStatusInfo(state=MediaState.DOWNLOADING, progress_percent=50.0),
            created_at=now - timedelta(minutes=i),
            requester_id=123456789012345678,
            requester_name="alice_" + ("*" * 30) + ("y" * 30),
        )
        for i in range(1, 12)
    ]
    embed_p1, window_p1 = MediaCog._build_requests_embed(rows, unchecked_count=3, page=1)
    embed_p2, window_p2 = MediaCog._build_requests_embed(rows, unchecked_count=3, page=2)
    assert window_p1.total_pages == 2
    assert window_p2.total_pages == 2
    assert len(embed_p1.description) <= 4096
    assert len(embed_p2.description) <= 4096
    combined = embed_p1.description + "\n" + embed_p2.description
    for i in range(1, 12):
        assert combined.count(f"LongTitle-{i:02d}-") == 1


@pytest.mark.asyncio
async def test_media_requests_pagination_and_pager_access_checks() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    now = datetime.now(UTC)
    reqs = [
        _make_request_row(
            f"r{i}",
            external_id=i,
            tmdb_id=1000 + i,
            title=f"Movie {i:02d}",
            created_at=now - timedelta(minutes=i),
        )
        for i in range(1, 13)
    ]
    fake_radarr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        get_commands=AsyncMock(return_value=[]),
        get_movie=AsyncMock(
            side_effect=lambda mid: {"id": mid, "tmdbId": 1000 + mid, "hasFile": False}
        ),
        get_grabbed_history=AsyncMock(return_value=[]),
    )

    viewer = _make_interaction(user_id=42)
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=reqs)),
        patch.object(cog, "_radarr", return_value=fake_radarr),
    ):
        await cog.requests_status.callback(cog, viewer)

    view = viewer.followup.send.await_args.kwargs["view"]
    assert isinstance(view, MediaRequestsPagerView)
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False

    # Wrong user is blocked
    stranger = _make_interaction(user_id=999)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.send_message.await_args.kwargs["ephemeral"] is True

    # Revoked allowlist user is blocked on page turn
    revoked = _make_interaction(user_id=42)
    with patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=False)):
        assert await view.interaction_check(revoked) is False
    assert "no longer on the list" in revoked.response.send_message.await_args.args[0]

    # Next & Prev work for allowed viewer
    with patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)):
        assert await view.interaction_check(viewer) is True
        await view.next_button.callback(viewer)
    page2_embed = viewer.response.edit_message.await_args.kwargs["embed"]
    assert "Page 2 of 2" in page2_embed.footer.text
    assert "Movie 11" in page2_embed.description
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True

    await view.prev_button.callback(viewer)
    page1_embed = viewer.response.edit_message.await_args.kwargs["embed"]
    assert "Page 1 of 2" in page1_embed.footer.text


# --- Cog: issue reports & log channel ---------------------------------------


@pytest.mark.asyncio
async def test_report_issue_posts_to_both_server_and_distinct_global_log() -> None:
    server_channel = SimpleNamespace(id=500, send=AsyncMock())
    log_channel = SimpleNamespace(id=600, send=AsyncMock())
    bot = _make_media_bot(log_channel_id=600, channels={500: server_channel, 600: log_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    interaction = _make_interaction()

    audit_mock = AsyncMock()
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.find_request_by_title", AsyncMock(return_value=None)),
        patch("shadow_bot.cogs.media.media_db.create_issue_report", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", audit_mock),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
    ):
        await cog.report_issue.callback(cog, interaction, "Arrival", "Wrong audio language")

    assert server_channel.send.await_count == 1
    assert log_channel.send.await_count == 1
    assert "Wrong audio language" in server_channel.send.await_args.args[0]
    for channel in (server_channel, log_channel):
        assert channel.send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert audit_mock.await_count == 1
    assert audit_mock.await_args.kwargs["event_type"] == "media_issue_reported"
    assert audit_mock.await_args.kwargs["actor_user_id"] == 42


@pytest.mark.asyncio
async def test_log_channel_prefers_per_guild_override_over_global_fallback() -> None:
    guild_log = SimpleNamespace(id=777, send=AsyncMock())
    global_log = SimpleNamespace(id=600, send=AsyncMock())
    bot = _make_media_bot(log_channel_id=600, channels={777: guild_log, 600: global_log})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    with patch(
        "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
        AsyncMock(return_value=777),
    ):
        ch = await cog._log_channel(guild_id=1)
    assert ch is guild_log

    with patch(
        "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
        AsyncMock(return_value=None),
    ):
        ch_fallback = await cog._log_channel(guild_id=1)
    assert ch_fallback is global_log


# --- Cog: daily poller (_check_one & poll) -----------------------------------


@pytest.mark.asyncio
async def test_check_one_notifies_configured_media_channel_over_request_channel() -> None:
    request_channel = SimpleNamespace(id=999, send=AsyncMock())
    media_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(channels={999: request_channel, 500: media_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    row = _make_request_row()

    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=row))

        async def __aexit__(self, *exc):
            return False

    bot.database.sessions.begin = lambda: _SessionCM()

    with (
        patch.object(
            cog,
            "_radarr",
            return_value=SimpleNamespace(
                get_movie=AsyncMock(return_value={"hasFile": True, "tmdbId": 329865})
            ),
        ),
        patch("shadow_bot.cogs.media.media_db.mark_downloaded", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
    ):
        await cog._check_one(row)  # type: ignore[arg-type]

    assert media_channel.send.await_count == 1
    assert request_channel.send.await_count == 0
    assert "Arrival" in media_channel.send.await_args.args[0]
    allowed = media_channel.send.await_args.kwargs["allowed_mentions"]
    assert allowed.to_dict() == {"parse": [], "users": [row.requested_by]}


@pytest.mark.asyncio
async def test_check_one_escapes_markdown_and_restricts_allowed_mentions() -> None:
    media_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(channels={500: media_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]
    row = _make_request_row(title="Movie *bold* _it_ @everyone", requested_by=42)

    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=row))

        async def __aexit__(self, *exc):
            return False

    bot.database.sessions.begin = lambda: _SessionCM()

    with (
        patch.object(
            cog,
            "_radarr",
            return_value=SimpleNamespace(
                get_movie=AsyncMock(return_value={"hasFile": True, "tmdbId": 329865})
            ),
        ),
        patch("shadow_bot.cogs.media.media_db.mark_downloaded", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
    ):
        await cog._check_one(row)  # type: ignore[arg-type]

    sent_msg = media_channel.send.await_args.args[0]
    assert r"Movie \*bold\* \_it\_ @everyone" in sent_msg
    assert media_channel.send.await_args.kwargs["allowed_mentions"].to_dict() == {
        "parse": [],
        "users": [42],
    }


@pytest.mark.asyncio
async def test_check_one_marks_failed_on_provider_id_mismatch_or_missing() -> None:
    media_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(channels={500: media_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    for bad_record in (
        {"hasFile": True, "tmdbId": 999999},
        {"hasFile": True},
    ):
        row = _make_request_row(tmdb_id=329865)

        class _SessionCM:
            def __init__(self, target_row=row) -> None:
                self._row = target_row

            async def __aenter__(self):
                return SimpleNamespace(get=AsyncMock(return_value=self._row))

            async def __aexit__(self, *exc):
                return False

        bot.database.sessions.begin = lambda: _SessionCM()
        mark_failed = AsyncMock()
        mark_dl = AsyncMock()
        media_channel.send.reset_mock()

        with (
            patch.object(
                cog,
                "_radarr",
                return_value=SimpleNamespace(get_movie=AsyncMock(return_value=bad_record)),
            ),
            patch("shadow_bot.cogs.media.media_db.mark_failed", mark_failed),
            patch("shadow_bot.cogs.media.media_db.mark_downloaded", mark_dl),
        ):
            checked = await cog._check_one(row)  # type: ignore[arg-type]

        assert checked is True
        assert mark_failed.await_count == 1
        assert mark_dl.await_count == 0
        assert media_channel.send.await_count == 0


@pytest.mark.asyncio
async def test_check_one_hidden_downloaded_marks_downloaded_silently() -> None:
    request_channel = SimpleNamespace(id=999, send=AsyncMock())
    media_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(
        channels={999: request_channel, 500: media_channel},
        radarr_hidden=frozenset({"/opt/plextnas/Movies_Private"}),
    )
    cog = MediaCog(bot)  # type: ignore[arg-type]
    row = _make_request_row(title="Private Film")

    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=row))

        async def __aexit__(self, *exc):
            return False

    bot.database.sessions.begin = lambda: _SessionCM()
    mark_dl = AsyncMock()

    with (
        patch.object(
            cog,
            "_radarr",
            return_value=SimpleNamespace(
                get_movie=AsyncMock(
                    return_value={
                        "hasFile": True,
                        "tmdbId": 329865,
                        "path": "/opt/plextnas/Movies_Private/Private Film (2016)",
                    }
                )
            ),
        ),
        patch("shadow_bot.cogs.media.media_db.mark_downloaded", mark_dl),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
    ):
        await cog._check_one(row)  # type: ignore[arg-type]

    assert mark_dl.await_count == 1
    assert media_channel.send.await_count == 0
    assert request_channel.send.await_count == 0


@pytest.mark.asyncio
async def test_poll_marks_404_failed_when_app_reachable_and_skips_during_outage() -> None:
    bot = _make_media_bot()
    cog = MediaCog(bot)  # type: ignore[arg-type]
    row = _make_request_row("req-404", external_id=404)

    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=row))

        async def __aexit__(self, *exc):
            return False

    bot.database.sessions.begin = lambda: _SessionCM()

    # Case 1: system status succeeds -> mark_failed IS called
    mark_failed_ok = AsyncMock()
    radarr_ok = SimpleNamespace(
        get_movie=AsyncMock(side_effect=ArrNotFoundError("404")),
        get_system_status=AsyncMock(return_value={"version": "5.0"}),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=[row])),
        patch("shadow_bot.cogs.media.media_db.mark_failed", mark_failed_ok),
        patch.object(cog, "_radarr", return_value=radarr_ok),
    ):
        await cog.poll.coro(cog)

    assert mark_failed_ok.await_count == 1

    # Case 2: system status ALSO fails (outage) -> mark_failed NOT called
    mark_failed_outage = AsyncMock()
    radarr_down = SimpleNamespace(
        get_movie=AsyncMock(side_effect=ArrNotFoundError("404")),
        get_system_status=AsyncMock(side_effect=ArrError("503 outage")),
    )
    with (
        patch("shadow_bot.cogs.media.media_db.pending_requests", AsyncMock(return_value=[row])),
        patch("shadow_bot.cogs.media.media_db.mark_failed", mark_failed_outage),
        patch.object(cog, "_radarr", return_value=radarr_down),
    ):
        await cog.poll.coro(cog)

    assert mark_failed_outage.await_count == 0
