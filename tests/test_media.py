from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shadow_bot.cogs.media import MediaCog
from shadow_bot.domain.media import (
    build_radarr_add_payload,
    build_sonarr_add_payload,
    filter_hidden_root_folders,
    movie_is_downloaded,
    parse_radarr_lookup,
    parse_sonarr_lookup,
    series_is_downloaded,
)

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
    # A series just added: statistics haven't been refreshed, so episodeCount
    # is still 0. That must never read as "complete".
    assert series_is_downloaded({"statistics": {"episodeCount": 0, "episodeFileCount": 0}}) is False
    assert series_is_downloaded({}) is False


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


def test_filter_hidden_root_folders_ignores_trailing_slash_and_case() -> None:
    (private,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "rootFolderPath": "/opt/plextnas/Movies_Private/"}]
    )
    kept = filter_hidden_root_folders([private], frozenset({"/OPT/plextnas/movies_private"}))
    assert kept == []


def test_filter_hidden_root_folders_keeps_not_yet_added_candidate() -> None:
    # id=0 (not in library) means no root_folder_path at all — it cannot be
    # "in" a hidden folder it was never added to.
    (candidate,) = parse_radarr_lookup([{**RADARR_RESULT, "id": 0}])
    assert candidate.root_folder_path is None
    kept = filter_hidden_root_folders([candidate], frozenset({"/opt/plextnas/Movies_Private"}))
    assert kept == [candidate]


def test_filter_hidden_root_folders_empty_set_is_a_no_op() -> None:
    (candidate,) = parse_radarr_lookup(
        [{**RADARR_RESULT, "id": 2, "rootFolderPath": "/opt/plextnas/Movies_Private"}]
    )
    assert filter_hidden_root_folders([candidate], frozenset()) == [candidate]


def test_media_cog_registers_channel_subgroup_under_media() -> None:
    cog = MediaCog(None)  # type: ignore[arg-type]
    top_level = {cmd.name: cmd for cmd in cog.get_app_commands()}
    assert "channel" not in top_level
    assert "media" in top_level
    media_subcommands = {cmd.name: cmd for cmd in top_level["media"].commands}
    assert {"allow", "revoke", "list", "channel"} <= set(media_subcommands)
    channel_subcommands = {cmd.name for cmd in media_subcommands["channel"].commands}
    assert channel_subcommands == {"set", "clear", "show"}


def _make_media_bot(
    *, log_channel_id: int | None = None, channels: dict[int, object] | None = None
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
        sonarr_url=None,
        sonarr_api_key=None,
    )
    bot = SimpleNamespace(
        settings=settings,
        database=SimpleNamespace(sessions=_Sessions()),
        http_session=MagicMock(),
        get_channel=lambda cid: channels.get(cid),
        fetch_channel=AsyncMock(side_effect=lambda cid: channels[cid]),
    )
    return bot


@pytest.mark.asyncio
async def test_handle_selection_posts_to_media_channel_and_dedups_log_channel() -> None:
    shared_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(log_channel_id=500, channels={500: shared_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42, mention="<@42>"),
        guild_id=1,
        channel_id=999,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    (candidate,) = parse_radarr_lookup([RADARR_RESULT])

    audit_mock = AsyncMock()
    with (
        patch("shadow_bot.cogs.media.media_db.is_allowed", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.media.media_db.create_request", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
        patch("shadow_bot.cogs.media.logging_db.record_bot_audit_event", audit_mock),
        patch(
            "shadow_bot.cogs.media.logging_db.get_media_log_channel_id",
            AsyncMock(return_value=None),
        ),
        patch.object(
            cog, "_radarr", return_value=SimpleNamespace(add=AsyncMock(return_value={"id": 77}))
        ),
    ):
        await cog.handle_selection(interaction, candidate, "movie")

    assert shared_channel.send.await_count == 1
    assert "Arrival (2016)" in shared_channel.send.await_args.args[0]
    assert shared_channel.send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert "<#500>" in interaction.followup.send.await_args.args[0]
    assert audit_mock.await_count == 1
    assert audit_mock.await_args.kwargs["event_type"] == "media_requested"
    assert audit_mock.await_args.kwargs["actor_user_id"] == 42


@pytest.mark.asyncio
async def test_report_issue_posts_to_both_server_and_distinct_global_log() -> None:
    server_channel = SimpleNamespace(id=500, send=AsyncMock())
    log_channel = SimpleNamespace(id=600, send=AsyncMock())
    bot = _make_media_bot(log_channel_id=600, channels={500: server_channel, 600: log_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42, mention="<@42>"),
        guild_id=1,
        channel_id=999,
        response=SimpleNamespace(send_message=AsyncMock()),
    )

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


@pytest.mark.asyncio
async def test_check_one_notifies_configured_media_channel_over_request_channel() -> None:
    request_channel = SimpleNamespace(id=999, send=AsyncMock())
    media_channel = SimpleNamespace(id=500, send=AsyncMock())
    bot = _make_media_bot(channels={999: request_channel, 500: media_channel})
    cog = MediaCog(bot)  # type: ignore[arg-type]

    row = SimpleNamespace(
        id="req-1",
        guild_id=1,
        channel_id=999,
        requested_by=42,
        media_type="movie",
        external_id=77,
        title="Arrival",
        status="pending",
    )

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
            return_value=SimpleNamespace(get_movie=AsyncMock(return_value={"hasFile": True})),
        ),
        patch("shadow_bot.cogs.media.media_db.mark_downloaded", AsyncMock()),
        patch("shadow_bot.cogs.media.media_db.get_media_channel", AsyncMock(return_value=500)),
    ):
        await cog._check_one(row)  # type: ignore[arg-type]

    assert media_channel.send.await_count == 1
    assert request_channel.send.await_count == 0
    assert "Arrival" in media_channel.send.await_args.args[0]
