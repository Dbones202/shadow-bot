"""Domain, Discord command, and filesystem integration tests for story archives."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import aiohttp
import discord
import pytest

from shadow_bot.cogs.archive import ArchiveCog
from shadow_bot.config import ConfigurationError, Settings
from shadow_bot.domain.archive import (
    ArchivedAttachment,
    ArchivedEmbed,
    ArchivedMessage,
    ArchivedMessageSnapshot,
    ArchivedPoll,
    ArchivedPollAnswer,
    ArchivedSticker,
    _md_external_url,
    group_story_turns,
    is_ooc_line,
    render_story_markdown,
    safe_media_filename,
    sanitize_slug,
    serialize_channel_json,
    speaker_key,
    strip_ooc_content,
)
from shadow_bot.services import archive
from shadow_bot.services.archive import ArchiveAlreadyRunningError, ArchiveService

NOW = datetime(2026, 12, 23, tzinfo=UTC)
OWNER_ID = 123456789012345678
COMMANDS = ("status", "list_archives", "archive_server", "archive_channel")
RUN_COMMANDS = ("archive_server", "archive_channel")
CDN_URL = "https://cdn.discordapp.com/attachments/story/scene.png"


@pytest.fixture
def settings_environment(monkeypatch):
    monkeypatch.setattr("shadow_bot.config.load_dotenv", lambda: None)
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.delenv("ARCHIVE_OWNER_ID", raising=False)
    monkeypatch.delenv("ARCHIVE_OUTPUT_DIR", raising=False)
    return monkeypatch


def test_archive_settings_are_optional(settings_environment):
    settings = Settings.from_environment()
    assert settings.archive_owner_id is None
    assert settings.archive_output_dir is None


def test_archive_settings_parse_owner_and_path(settings_environment, tmp_path):
    output = tmp_path / "story archive"
    settings_environment.setenv("ARCHIVE_OWNER_ID", f" {OWNER_ID} ")
    settings_environment.setenv("ARCHIVE_OUTPUT_DIR", f" {output} ")
    settings = Settings.from_environment()
    assert settings.archive_owner_id == OWNER_ID
    assert settings.archive_output_dir == output


@pytest.mark.parametrize("value", ["nope", "0", "-1"])
def test_archive_settings_reject_invalid_owner(settings_environment, value):
    settings_environment.setenv("ARCHIVE_OWNER_ID", value)
    with pytest.raises(ConfigurationError, match="ARCHIVE_OWNER_ID"):
        Settings.from_environment()


@pytest.mark.parametrize(
    ("name", "slug", "filename"),
    [
        ("../scene.PNG", "scene.PNG", "12_0_scene.png"),
        (r"..\scene.PNG", "scene.PNG", "12_0_scene.png"),
        ("/etc/passwd", "etc-passwd", "12_0_passwd"),
        ("Café 雪.png", "Cafe-.png", "12_0_Cafe.png"),
        ("雪", "item", "12_0_file"),
        ("", "item", "12_0_file"),
        *(
            (name, f"_{name}", f"12_0__{name}")
            for name in ("CON", "PRN", "AUX", "NUL", "COM1", "LPT1")
        ),
    ],
)
def test_slug_and_media_filename_are_safe_components(name, slug, filename):
    assert sanitize_slug(name) == slug
    assert safe_media_filename(12, 0, name) == filename
    for component in (slug, filename):
        assert PureWindowsPath(component).name == component
        assert "/" not in component


def test_long_names_are_bounded_and_media_retains_extension():
    assert len(sanitize_slug("x" * 500)) == 64
    filename = safe_media_filename(12, 0, f"{'x' * 500}.PNG")
    assert len(filename) == 120
    assert filename.endswith(".png")


def story_message(message_id, minutes=0, **changes):
    return replace(
        ArchivedMessage(
            id=message_id,
            channel_id=10,
            author_id=20,
            author_name="author",
            author_display_name="Narrator",
            author_is_bot=False,
            webhook_id=None,
            created_at=NOW + timedelta(minutes=minutes),
            edited_at=None,
            content="Story begins.",
        ),
        **changes,
    )


def test_story_turns_split_on_long_gap_reply_and_system_message():
    messages = [
        story_message(1),
        story_message(2, 30),
        story_message(3, 61),
        story_message(4, 62, reply_to_message_id=1),
        story_message(5, 63, message_type="pins_add"),
        story_message(6, 64),
    ]
    assert [[m.id for m in turn] for turn in group_story_turns(messages)] == [
        [1, 2],
        [3],
        [4],
        [5],
        [6],
    ]
    assert group_story_turns(messages, merge_consecutive=False) == [[msg] for msg in messages]


def test_webhook_character_name_is_part_of_speaker_identity():
    first = story_message(1, webhook_id=90, author_display_name="Lark")
    second = story_message(2, webhook_id=90, author_display_name="Wren")
    third = story_message(3, webhook_id=90, author_display_name="Wren")
    assert speaker_key(first) != speaker_key(second)
    assert speaker_key(second) == speaker_key(third)
    assert group_story_turns([first, second, third]) == [[first], [second, third]]


@pytest.mark.parametrize(
    "line",
    [
        "((aside))",
        "((aside)",
        "// aside",
        "[[aside]]",
        "[OOC: aside]",
        "(ooc: aside)",
        "OOC: aside",
    ],
)
def test_ooc_filter_keeps_urls_and_leaves_raw_content_untouched(line):
    url = "https://example.com"
    raw = f"{line}\r\n{url}"
    msg = story_message(1, content=raw)
    assert is_ooc_line(line)
    assert not is_ooc_line(url)
    assert strip_ooc_content(raw) == url
    assert line not in render_story([msg], filter_ooc=True)
    assert url in render_story([msg], filter_ooc=True)
    assert line in render_story([msg], filter_ooc=False)
    payload = json.loads(serialize_channel_json({"channel_id": 10}, [msg]))
    assert payload["channel"]["channel_id"] == 10
    assert payload["message_count"] == 1
    assert payload["messages"][0]["content"] == raw
    assert payload["messages"][0]["created_at"] == NOW.isoformat()


def render_story(messages, **options):
    return render_story_markdown(
        "scene",
        guild_name="Guild",
        category_name="Story",
        topic=None,
        messages=messages,
        **options,
    )


@pytest.mark.parametrize("prefix", ["../../media", "../../../media"])
def test_markdown_renders_media_reply_pin_embed_and_sticker(prefix):
    first = story_message(1)
    reply = story_message(
        2,
        pinned=True,
        reply_to_message_id=1,
        message_type="reply",
        attachments=(
            ArchivedAttachment(1, "scene (1).png", "image/png", 4, CDN_URL, "10/scene (1).png"),
            ArchivedAttachment(2, "notes.txt", "text/plain", 4, CDN_URL, "10/notes.txt"),
        ),
        embeds=(ArchivedEmbed(title="Map", description="A forest", fields=(("Region", "North"),)),),
        stickers=(ArchivedSticker(3, "Wave", "png", CDN_URL, "10/wave.png"),),
    )
    rendered = render_story([first, reply], media_rel_prefix=prefix)
    assert f"![scene (1).png]({prefix}/10/scene%20%281%29.png)" in rendered
    assert f"[Attachment: notes.txt (4 B)]({prefix}/10/notes.txt)" in rendered
    assert f"![Sticker: Wave]({prefix}/10/wave.png)" in rendered
    assert 'Replying to Narrator: "Story begins."' in rendered
    assert "📌" in rendered
    assert "> **Map**" in rendered
    assert "> A forest" in rendered
    assert "> **Region:** North" in rendered
    assert "No messages in this channel." in render_story([])


async def stream(*values) -> AsyncIterator:
    for value in values:
        if isinstance(value, Exception):
            raise value
        yield value


def discord_error(kind=discord.HTTPException, *, status=500):
    return kind(SimpleNamespace(status=status, reason="Test response"), "test failure")


def text_channel(channel_id, *, position=0, category=None, kind=discord.TextChannel):
    channel = MagicMock(spec=kind)
    channel.id = channel_id
    channel.name = f"scene-{channel_id}"
    channel.position = position
    channel.category = category
    channel.topic = None
    channel.threads = []
    channel.archived_threads.side_effect = lambda **_: stream()
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, read_message_history=True, manage_threads=True
    )
    if kind is discord.TextChannel:
        channel.history.side_effect = lambda **_: stream()
        channel.is_news.return_value = False
    return channel


def thread(thread_id, parent, *, minutes=0, archived=False):
    channel = MagicMock(spec=discord.Thread)
    channel.id = thread_id
    channel.name = f"thread-{thread_id}"
    channel.parent = parent
    channel.parent_id = parent.id
    channel.created_at = NOW + timedelta(minutes=minutes)
    channel.archived = archived
    channel.locked = False
    channel.permissions_for.return_value = parent.permissions_for.return_value
    channel.history.side_effect = lambda **_: stream()
    return channel


def guild_with(*channels, forums=()):
    return SimpleNamespace(
        id=99,
        name="Story Guild",
        owner_id=33,
        me=object(),
        text_channels=list(channels),
        forums=list(forums),
    )


def bot_message(channel, *, content="The scene begins.\nOOC: pause", url=CDN_URL):
    attachment = SimpleNamespace(
        id=700,
        filename="scene picture.png",
        content_type="image/png",
        size=4,
        url=url,
    )
    return SimpleNamespace(
        id=500 + channel.id,
        channel=channel,
        created_at=NOW,
        edited_at=None,
        author=SimpleNamespace(id=12, name="writer", display_name="Narrator", bot=False),
        webhook_id=None,
        content=content,
        pinned=True,
        type=discord.MessageType.default,
        reference=None,
        attachments=[attachment],
        embeds=[],
        stickers=[],
        reactions=[],
    )


def http_session(*, status=200, content_length=4, chunks=(b"data",)):
    response = SimpleNamespace(
        status=status,
        content_length=content_length,
        content=SimpleNamespace(iter_chunked=MagicMock(side_effect=lambda _: stream(*chunks))),
    )
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    return session


@pytest.fixture
def bot(tmp_path):
    return SimpleNamespace(
        settings=SimpleNamespace(
            archive_owner_id=OWNER_ID,
            archive_output_dir=tmp_path,
            bot_owner_ids={11},
            media_owner_id=22,
            enable_message_content_intent=True,
        ),
        intents=discord.Intents(message_content=True),
        http_session=http_session(),
    )


def interaction_for(user_id, *, administrator=False):
    channel = text_channel(10)
    return SimpleNamespace(
        user=SimpleNamespace(
            id=user_id,
            guild_permissions=discord.Permissions(administrator=administrator),
            send=AsyncMock(),
        ),
        guild=guild_with(channel),
        channel=channel,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def invoke(cog, command, interaction, **options):
    await getattr(cog, command).callback(cog, interaction, **options)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    ("configured_owner", "user_id", "administrator"),
    [
        (None, OWNER_ID, False),
        (None, 11, True),
        (None, 22, False),
        (None, 33, False),
        (OWNER_ID, 11, False),
        (OWNER_ID, 22, False),
        (OWNER_ID, 33, False),
        (OWNER_ID, 44, True),
        (OWNER_ID, 55, False),
    ],
    ids=[
        "unset-prospective-owner",
        "unset-bot-owner-admin",
        "unset-media-owner",
        "unset-guild-owner",
        "bot-owner",
        "media-owner",
        "guild-owner",
        "admin",
        "member",
    ],
)
async def test_archive_commands_refuse_every_caller_except_configured_owner(
    bot,
    command,
    configured_owner,
    user_id,
    administrator,
):
    bot.settings.archive_owner_id = configured_owner
    cog = ArchiveCog(bot)
    cog.service = MagicMock(spec=ArchiveService)
    interaction = interaction_for(user_id, administrator=administrator)

    await invoke(cog, command, interaction)

    interaction.response.send_message.assert_awaited_once()
    assert "permission" in interaction.response.send_message.call_args.args[0]
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.response.defer.assert_not_awaited()
    interaction.edit_original_response.assert_not_awaited()
    interaction.followup.send.assert_not_awaited()
    interaction.user.send.assert_not_awaited()
    assert cog.service.mock_calls == []


@pytest.mark.parametrize("command", RUN_COMMANDS)
@pytest.mark.parametrize(("configured", "runtime"), [(False, True), (True, False), (False, False)])
async def test_run_commands_require_both_message_content_intent_flags(
    bot,
    command,
    configured,
    runtime,
):
    cog = ArchiveCog(bot)
    bot.settings.enable_message_content_intent = configured
    bot.intents.message_content = runtime
    cog.service.archive_guild = AsyncMock()
    cog.service.archive_channel = AsyncMock()
    interaction = interaction_for(OWNER_ID)

    await invoke(cog, command, interaction)

    interaction.response.send_message.assert_awaited_once()
    assert "Message Content Intent" in interaction.response.send_message.call_args.args[0]
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
    interaction.response.defer.assert_not_awaited()
    cog.service.archive_guild.assert_not_awaited()
    cog.service.archive_channel.assert_not_awaited()


def assert_embed_limits(embed):
    assert len(embed.description or "") <= 4096
    assert len(embed) <= 6000
    assert all(len(field.value) <= 1024 for field in embed.fields)


async def test_owner_status_and_list_are_ephemeral(bot):
    cog = ArchiveCog(bot)
    interaction = interaction_for(OWNER_ID)
    await invoke(cog, "status", interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.response.send_message.assert_not_awaited()
    message = interaction.followup.send.call_args
    assert message.kwargs["ephemeral"] is True
    embed = message.kwargs["embed"]
    assert embed.title == "Archive Readiness"
    assert {field.name: field.value for field in embed.fields}["Readable Channels"] == "1"
    assert "writable" in embed.fields[2].value
    assert_embed_limits(embed)

    await cog.service.archive_guild(interaction.guild, requested_by_user_id=OWNER_ID)
    interaction = interaction_for(OWNER_ID)
    await invoke(cog, "list_archives", interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.response.send_message.assert_not_awaited()
    message = interaction.followup.send.call_args
    assert message.kwargs["ephemeral"] is True
    embed = message.kwargs["embed"]
    assert embed.title.startswith("Saved Archives")
    assert "**Story Guild**" in embed.description
    assert "Channels: 1" in embed.description
    assert_embed_limits(embed)


@pytest.mark.parametrize("command", RUN_COMMANDS)
async def test_exact_owner_runs_archive_and_edits_ephemeral_original(bot, command):
    cog = ArchiveCog(bot)
    interaction = interaction_for(OWNER_ID)
    await invoke(cog, command, interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.response.send_message.assert_not_awaited()
    edits = interaction.edit_original_response.await_args_list
    assert any("Archiving" in edit.kwargs.get("content", "") for edit in edits[:-1])
    assert "Archive Complete" in edits[-1].kwargs["embed"].title
    assert_embed_limits(edits[-1].kwargs["embed"])
    interaction.followup.send.assert_not_awaited()
    interaction.user.send.assert_not_awaited()


@pytest.mark.parametrize("followup_expires", [False, True])
async def test_completion_uses_ephemeral_followup_then_owner_dm(bot, followup_expires):
    interaction = interaction_for(OWNER_ID)
    interaction.edit_original_response.side_effect = discord_error(discord.NotFound, status=404)
    if followup_expires:
        interaction.followup.send.side_effect = discord_error(discord.NotFound, status=404)

    await invoke(ArchiveCog(bot), "archive_server", interaction)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    embed = interaction.followup.send.call_args.kwargs["embed"]
    if followup_expires:
        interaction.user.send.assert_awaited_once_with(embed=embed)
    else:
        interaction.user.send.assert_not_awaited()


async def test_status_embed_handles_maximum_length_channel_names(bot):
    interaction = interaction_for(OWNER_ID)
    channels = [text_channel(number) for number in range(20)]
    for number, channel in enumerate(channels):
        channel.name = str(number).ljust(100, "x")
        perms = channel.permissions_for.return_value
        perms.view_channel = number >= 10
        perms.manage_threads = False
    interaction.guild = guild_with(*channels)

    await invoke(ArchiveCog(bot), "status", interaction)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.response.send_message.assert_not_awaited()
    assert_embed_limits(interaction.followup.send.call_args.kwargs["embed"])


async def test_archive_list_embed_is_bounded(bot, tmp_path):
    cog = ArchiveCog(bot)
    cog.service.list_archives = AsyncMock(
        return_value=[
            archive.SavedArchiveSummary(
                guild_id=index,
                guild_name="x" * 100,
                scope="guild",
                completed_at=NOW.isoformat(),
                channel_count=1,
                skipped_count=0,
                total_messages=2,
                total_media_downloaded=1,
                total_media_failed=0,
                archive_dir=tmp_path / ("y" * 240),
            )
            for index in range(20)
        ]
    )
    interaction = interaction_for(OWNER_ID)

    await invoke(cog, "list_archives", interaction)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.response.send_message.assert_not_awaited()
    message = interaction.followup.send.call_args
    assert message.kwargs["ephemeral"] is True
    assert len(message.kwargs["embed"].description) > 3000
    assert_embed_limits(message.kwargs["embed"])


async def test_guild_archive_writes_ordered_deduplicated_records_and_resolvable_links(bot):
    category = SimpleNamespace(id=33, name="Campaign", position=2)
    later = text_channel(20, position=4, category=category)
    first = text_channel(10, position=2)
    forum = text_channel(30, position=0, category=category, kind=discord.ForumChannel)
    active = thread(11, first, minutes=1)
    public = thread(12, first, minutes=2, archived=True)
    private_thread = thread(13, first, minutes=3, archived=True)
    forum_active = thread(31, forum, minutes=1)
    forum_archived = thread(32, forum, minutes=2, archived=True)
    first.threads = [active]
    first.archived_threads.side_effect = lambda *, limit, private: (
        stream(private_thread) if private else stream(public, active)
    )
    forum.threads = [forum_active]
    forum.archived_threads.side_effect = lambda *, limit: stream(forum_archived)
    expected = [first, active, public, private_thread, forum_active, forum_archived, later]
    for channel in expected:
        message = bot_message(channel)
        channel.history.side_effect = lambda message=message, **_: stream(message)

    result = await ArchiveService(bot).archive_guild(
        guild_with(later, first, forums=[forum]),
        requested_by_user_id=OWNER_ID,
        filter_ooc=True,
    )

    payload = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert payload["scope"] == "guild"
    assert payload["requested_by_user_id"] == OWNER_ID
    assert payload["total_messages"] == payload["total_media_downloaded"] == len(expected)
    assert payload["total_media_failed"] == 0
    assert payload["skipped"] == []
    assert [record["channel_id"] for record in payload["channels"]] == [c.id for c in expected]
    readme = result.readme_path.read_text(encoding="utf-8")
    assert "## Table of Contents" in readme
    assert "## Audit" in readme
    for channel, record in zip(expected, payload["channels"], strict=True):
        json_path = result.output_dir / record["json_relpath"]
        md_path = result.output_dir / record["markdown_relpath"]
        assert "\\" not in record["json_relpath"] + record["markdown_relpath"]
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        assert raw["channel"]["channel_id"] == channel.id
        assert raw["messages"][0]["content"] == bot_message(channel).content
        markdown = md_path.read_text(encoding="utf-8")
        assert "OOC: pause" not in markdown
        prefix = "../../../media/" if record["kind"] == "thread" else "../../media/"
        (link,) = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", markdown)
        assert link.startswith(prefix)
        local_path = (md_path.parent / unquote(link)).resolve()
        assert local_path.is_relative_to(result.output_dir / "media")
        assert local_path.read_bytes() == b"data"
        assert f"[Story]({record['markdown_relpath']})" in readme
        assert f"[JSON]({record['json_relpath']})" in readme
        channel.history.assert_called_once_with(limit=None, oldest_first=True)
    assert payload["channels"][3]["archived"] is True
    assert payload["channels"][4]["parent_channel_id"] == forum.id


async def test_raw_archive_preserves_attachment_and_message_reference_metadata(bot):
    channel = text_channel(10)
    message = bot_message(channel)
    message.type = discord.MessageType.reply
    message.flags = discord.MessageFlags(suppress_embeds=True, silent=True)
    message.reference = discord.MessageReference(message_id=37, channel_id=38, guild_id=39)
    (attachment,) = message.attachments
    attachment.description = "Entrée to the forest"
    attachment.is_spoiler = lambda: True
    attachment.width = 640
    attachment.height = 480
    channel.history.side_effect = lambda **_: stream(message)

    result = await ArchiveService(bot).archive_channel(
        guild_with(channel), channel, requested_by_user_id=OWNER_ID, download_media=False
    )

    (record,) = result.manifest.channels
    raw = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    (raw_message,) = raw["messages"]
    assert raw_message["flags"] == message.flags.value
    assert raw_message["reply_to_message_id"] == 37
    assert raw_message["reply_to_channel_id"] == 38
    assert raw_message["reply_to_guild_id"] == 39
    (raw_attachment,) = raw_message["attachments"]
    assert raw_attachment["description"] == "Entrée to the forest"
    assert raw_attachment["spoiler"] is True
    assert raw_attachment["width"] == 640
    assert raw_attachment["height"] == 480


@pytest.mark.parametrize(
    ("kind", "include_threads", "expected_ids"),
    [
        ("text", True, [10, 11]),
        ("text", False, [10]),
        ("forum", True, [11]),
        ("forum", False, []),
        ("thread", True, [11]),
    ],
)
async def test_targeted_archive_handles_text_forum_and_standalone_thread(
    bot,
    kind,
    include_threads,
    expected_ids,
):
    parent = text_channel(10, kind=discord.ForumChannel if kind == "forum" else discord.TextChannel)
    child = thread(11, parent)
    parent.threads = [child]
    target = child if kind == "thread" else parent

    result = await ArchiveService(bot).archive_channel(
        guild_with(),
        target,
        requested_by_user_id=OWNER_ID,
        include_threads=include_threads,
    )

    assert result.manifest.scope == f"channel:{target.id}"
    assert [record.channel_id for record in result.manifest.channels] == expected_ids
    if not include_threads or kind == "thread":
        parent.archived_threads.assert_not_called()


async def test_guild_archive_isolates_permission_listing_and_history_failures(bot):
    invisible, unreadable, timeout, http, healthy = [text_channel(idx) for idx in range(1, 6)]
    invisible.permissions_for.return_value.view_channel = False
    unreadable.permissions_for.return_value.read_message_history = False
    timeout.history.side_effect = lambda **_: stream(TimeoutError())
    http.history.side_effect = lambda **_: stream(discord_error())

    def archived_threads(*, limit, private):
        failure = discord_error(discord.Forbidden, status=403)
        return stream(failure) if private else stream()

    healthy.archived_threads.side_effect = archived_threads

    result = await ArchiveService(bot).archive_guild(
        guild_with(invisible, unreadable, timeout, http, healthy),
        requested_by_user_id=OWNER_ID,
    )

    assert [record.channel_id for record in result.manifest.channels] == [healthy.id]
    skipped = {record.channel_id: record.reason for record in result.manifest.skipped}
    assert "permission" in skipped[invisible.id]
    assert "permission" in skipped[unreadable.id]
    assert "Failed to read message history" in skipped[timeout.id]
    assert "500" in skipped[http.id]
    assert "private archived threads" in skipped[healthy.id]
    assert "403" in skipped[healthy.id]
    invisible.history.assert_not_called()
    unreadable.history.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/example",
        "https://192.168.1.1/example",
        "https://evil.example/example",
        "http://cdn.discordapp.com/example",
    ],
)
async def test_archive_does_not_fetch_disallowed_media_urls(bot, url):
    channel = text_channel(10)
    channel.history.side_effect = lambda **_: stream(bot_message(channel, url=url))
    result = await ArchiveService(bot).archive_guild(
        guild_with(channel),
        requested_by_user_id=OWNER_ID,
    )
    bot.http_session.get.assert_not_called()
    assert result.manifest.total_media_failed == 1
    (record,) = result.manifest.channels
    data = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    assert "Disallowed" in data["messages"][0]["attachments"][0]["download_error"]


async def test_media_requests_disable_automatic_redirects(bot, tmp_path):
    bot.http_session = http_session(status=302)
    root = tmp_path / "media"
    root.mkdir()
    success, error = await ArchiveService(bot)._download_media_file(
        CDN_URL,
        root / "image.png",
        root,
    )
    assert not success
    assert error
    assert bot.http_session.get.call_args.kwargs.get("allow_redirects") is False


@pytest.mark.parametrize(
    ("status", "content_length", "chunks", "error"),
    [
        (200, 9, (b"1234",), "limit"),
        (200, None, (b"1234", b"56789"), "limit"),
        (503, None, (), "503"),
        (200, None, (b"1234", TimeoutError()), "TimeoutError"),
    ],
    ids=["content-length", "stream-limit", "http-status", "stream-timeout"],
)
async def test_media_error_is_recorded_and_partial_file_removed(
    bot,
    monkeypatch,
    status,
    content_length,
    chunks,
    error,
):
    monkeypatch.setattr(archive, "MAX_MEDIA_BYTES", 8)
    bot.http_session = http_session(status=status, content_length=content_length, chunks=chunks)
    channel = text_channel(10)
    channel.history.side_effect = lambda **_: stream(bot_message(channel))
    result = await ArchiveService(bot).archive_guild(
        guild_with(channel),
        requested_by_user_id=OWNER_ID,
    )

    assert result.manifest.total_messages == 1
    assert result.manifest.total_media_failed == 1
    assert result.manifest.total_media_downloaded == 0
    (record,) = result.manifest.channels
    data = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    (attachment,) = data["messages"][0]["attachments"]
    assert error in attachment["download_error"]
    assert attachment["local_path"] is None
    assert not any(path.is_file() for path in (result.output_dir / "media").rglob("*"))
    bot.http_session.get.return_value.__aexit__.assert_awaited_once()


async def test_guild_lock_blocks_other_runs_and_releases_after_failure(bot):
    service = ArchiveService(bot)
    guild = guild_with(text_channel(10))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def progress(_):
        entered.set()
        await release.wait()
        raise RuntimeError("progress failure")

    run = asyncio.create_task(
        service.archive_guild(guild, requested_by_user_id=OWNER_ID, progress_cb=progress)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert service.is_running(guild.id)
        with pytest.raises(ArchiveAlreadyRunningError):
            await service.archive_guild(guild, requested_by_user_id=OWNER_ID)
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="progress failure"):
            await run

    assert not service.is_running(guild.id)
    result = await service.archive_guild(guild, requested_by_user_id=OWNER_ID)
    assert result.manifest_path.is_file()


@pytest.mark.parametrize("command", RUN_COMMANDS)
@pytest.mark.parametrize("race_after_defer", [False, True])
async def test_cog_reports_concurrent_run_privately(bot, command, race_after_defer):
    cog = ArchiveCog(bot)
    interaction = interaction_for(OWNER_ID)
    cog.service.is_running = MagicMock(return_value=not race_after_defer)
    error = ArchiveAlreadyRunningError("An archive is already running.")
    cog.service.archive_guild = AsyncMock(side_effect=error)
    cog.service.archive_channel = AsyncMock(side_effect=error)

    await invoke(cog, command, interaction)

    if race_after_defer:
        response = interaction.followup.send
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    else:
        response = interaction.response.send_message
        interaction.response.defer.assert_not_awaited()
    response.assert_awaited_once()
    assert "already running" in response.call_args.args[0]
    assert response.call_args.kwargs["ephemeral"] is True


async def test_timestamp_collisions_and_archive_list_skip_corrupt_manifest(bot, monkeypatch):
    times = iter([NOW, NOW, NOW, NOW + timedelta(seconds=1)])
    monkeypatch.setattr(archive, "datetime", SimpleNamespace(now=lambda _: next(times)))
    service = ArchiveService(bot)
    guild = guild_with()

    first = await service.archive_guild(guild, requested_by_user_id=OWNER_ID)
    second = await service.archive_guild(guild, requested_by_user_id=OWNER_ID)
    assert first.output_dir != second.output_dir
    assert second.output_dir.name == f"{first.output_dir.name}_1"
    corrupt = first.output_dir.parent / "corrupt"
    corrupt.mkdir()
    (corrupt / "manifest.json").write_text("{broken", encoding="utf-8")
    summaries = await service.list_archives()
    assert [item.archive_dir for item in summaries] == [second.output_dir, first.output_dir]
    assert all(item.guild_id == guild.id for item in summaries)


async def test_archive_keeps_attachment_and_embed_with_same_filename(bot):
    channel = text_channel(10)
    message = bot_message(channel)
    message.attachments[0].filename = "scene.png"
    embed_url = "https://media.discordapp.net/attachments/another/scene.png"
    message.embeds.append(discord.Embed(title="Scene").set_image(url=embed_url))
    channel.history.side_effect = lambda **_: stream(message)
    sessions = {
        CDN_URL: http_session(chunks=(b"attachment",)),
        embed_url: http_session(chunks=(b"embedded",)),
    }
    bot.http_session.get.side_effect = lambda url, **options: sessions[url].get(url, **options)

    result = await ArchiveService(bot).archive_channel(
        guild_with(channel),
        channel,
        requested_by_user_id=OWNER_ID,
    )

    (record,) = result.manifest.channels
    assert result.manifest.total_media_downloaded == 2
    data = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    (saved_message,) = data["messages"]
    attachment = result.output_dir / "media" / saved_message["attachments"][0]["local_path"]
    embedded = result.output_dir / "media" / saved_message["embeds"][0]["image_local_path"]
    assert attachment != embedded
    assert attachment.read_bytes() == b"attachment"
    assert embedded.read_bytes() == b"embedded"


async def test_thread_without_cached_parent_is_recorded_as_skipped(bot):
    parent = text_channel(10)
    orphaned = thread(11, parent)
    orphaned.parent = None
    orphaned.permissions_for.side_effect = discord.ClientException("Parent channel not found")
    parent.threads = [orphaned]

    result = await ArchiveService(bot).archive_guild(
        guild_with(parent),
        requested_by_user_id=OWNER_ID,
    )

    assert [record.channel_id for record in result.manifest.channels] == [parent.id]
    assert [record.channel_id for record in result.manifest.skipped] == [orphaned.id]


async def test_completion_embed_bounds_multiple_skip_reasons(bot):
    cog = ArchiveCog(bot)
    interaction = interaction_for(OWNER_ID)
    channels = [text_channel(idx) for idx in range(1, 6)]
    for channel in channels:
        channel.name = str(channel.id).ljust(100, "x")
        failure = discord.HTTPException(
            SimpleNamespace(status=500, reason="Test response"),
            "detail " * 60,
        )
        channel.history.side_effect = lambda failure=failure, **_: stream(failure)
    interaction.guild = guild_with(*channels)

    await invoke(cog, "archive_server", interaction)

    assert_embed_limits(interaction.edit_original_response.call_args.kwargs["embed"])


def test_ooc_filter_also_applies_to_reply_quotes():
    original = story_message(1, content="OOC: planning note\nThe story starts.")
    reply = story_message(2, message_type="reply", reply_to_message_id=1)
    filtered = render_story([original, reply], filter_ooc=True)

    assert "planning note" not in filtered
    assert 'Replying to Narrator: "The story starts."' in filtered


def test_embed_title_keeps_external_url_as_an_absolute_link():
    link = "https://example.com/map?chapter=1&scene=2"
    msg = story_message(1, embeds=(ArchivedEmbed(title="Map", url=link),))
    assert f"[Map]({link})" in render_story([msg])


def link_directory(link: Path, target: Path) -> None:
    if os.name == "nt":
        # Directory junctions also exercise path resolution without symlink privileges.
        from _winapi import CreateJunction

        CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


async def test_media_rejects_existing_symlink_outside_media_root(bot, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_dir = root / "linked"
    link_directory(linked_dir, outside)

    success, error = await ArchiveService(bot)._download_media_file(
        CDN_URL,
        linked_dir / "image.png",
        root,
    )

    assert not success
    assert "escapes media directory" in error
    bot.http_session.get.assert_not_called()
    assert not list(outside.iterdir())


async def test_media_rejects_media_root_outside_archive_root(bot, tmp_path):
    root = tmp_path / "archives"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    media_root = root / "media"
    link_directory(media_root, outside)

    success, error = await ArchiveService(bot)._download_media_file(
        CDN_URL, media_root / "image.png", media_root, output_root=root.resolve()
    )

    assert not success
    assert "escapes media directory" in error
    bot.http_session.get.assert_not_called()
    assert not list(outside.iterdir())


async def test_archive_output_stays_within_configured_root_with_existing_directory_link(
    bot,
    tmp_path,
):
    root = tmp_path / "archives"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    bot.settings.archive_output_dir = root
    link_directory(root / "Story-Guild_99", outside)
    service = ArchiveService(bot)

    try:
        result = await service.archive_guild(guild_with(), requested_by_user_id=OWNER_ID)
    except archive.ArchiveConfigurationError:
        pass
    else:
        assert result.output_dir.resolve().is_relative_to(root.resolve())
    assert not list(outside.iterdir())


async def test_cancelling_stream_closes_file_and_removes_partial_media(bot, tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pending_body(_):
        yield b"data"
        entered.set()
        await release.wait()

    response = bot.http_session.get.return_value.__aenter__.return_value
    response.content.iter_chunked.side_effect = pending_body
    root = tmp_path / "media"
    root.mkdir()
    target = root / "image.png"
    task = asyncio.create_task(ArchiveService(bot)._download_media_file(CDN_URL, target, root))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    bot.http_session.get.return_value.__aexit__.assert_awaited_once()
    assert not target.exists()


async def test_cancelling_while_media_file_is_opened_closes_and_removes_it(
    bot, tmp_path, monkeypatch
):
    loop = asyncio.get_running_loop()
    opened = asyncio.Event()
    release = Event()
    worker_finished = asyncio.Event()
    handles = []
    open_media = archive._open_file_contained

    def delayed_open(*args, **kwargs):
        try:
            handle = open_media(*args, **kwargs)
            handles.append(handle)
            loop.call_soon_threadsafe(opened.set)
            release.wait(timeout=5)
            return handle
        finally:
            loop.call_soon_threadsafe(worker_finished.set)

    monkeypatch.setattr(archive, "_open_file_contained", delayed_open)
    root = tmp_path / "media"
    root.mkdir()
    target = root / "image.png"
    task = asyncio.create_task(ArchiveService(bot)._download_media_file(CDN_URL, target, root))
    try:
        await asyncio.wait_for(opened.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        await asyncio.wait_for(worker_finished.wait(), timeout=5)

        (handle,) = handles
        assert handle.closed
        assert not target.exists()
    finally:
        release.set()
        for handle in handles:
            handle.close()


async def test_cancelling_while_media_close_is_queued_closes_and_removes_file(
    bot, tmp_path, monkeypatch
):
    loop = asyncio.get_running_loop()
    run_in_executor = loop.run_in_executor
    queued_close = loop.create_future()
    close_result = loop.create_future()
    open_file = archive._open_file_contained
    handles = []

    def track_handle(*args, **kwargs):
        handle = open_file(*args, **kwargs)
        handles.append(handle)
        return handle

    def queue_close(executor, callback, *args):
        if callback.__name__ == "_close_target":
            queued_close.set_result(callback)
            return close_result
        return run_in_executor(executor, callback, *args)

    monkeypatch.setattr(archive, "_open_file_contained", track_handle)
    monkeypatch.setattr(loop, "run_in_executor", queue_close)
    root = tmp_path / "media"
    root.mkdir()
    target = root / "image.png"
    task = asyncio.create_task(ArchiveService(bot)._download_media_file(CDN_URL, target, root))
    try:
        close = await asyncio.wait_for(queued_close, timeout=5)
        (handle,) = handles
        assert not handle.closed
        assert target.exists()

        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done
        with pytest.raises(asyncio.CancelledError):
            await task

        assert handle.closed
        assert not target.exists()
        with pytest.raises(asyncio.CancelledError):
            await run_in_executor(None, close)
    finally:
        close_result.cancel()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for handle in handles:
            handle.close()


def test_allocate_run_dir_creates_missing_output_root_before_posix_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_root = tmp_path / "nested" / "archives"
    assert not missing_root.exists()

    seen_root_exists: list[bool] = []

    def fake_open_parent_dir_fd_posix(
        root_resolved: Path,
        rel_parts: tuple[str, ...],
        *,
        create: bool,
        label: str = "archive directory",
    ) -> int:
        seen_root_exists.append(root_resolved.is_dir())
        target = root_resolved.joinpath(*rel_parts)
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return 12345

    real_mkdir = os.mkdir

    def fake_mkdir(name: str | Path, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if dir_fd is None:
            real_mkdir(name, mode)
            return
        assert dir_fd == 12345
        (missing_root / "Guild_42" / name).mkdir(parents=True, exist_ok=False)

    monkeypatch.setattr("shadow_bot.services.archive._HAS_POSIX_DIR_FD", True)
    monkeypatch.setattr(
        "shadow_bot.services.archive._open_parent_dir_fd_posix",
        fake_open_parent_dir_fd_posix,
    )
    monkeypatch.setattr("shadow_bot.services.archive.os.mkdir", fake_mkdir)
    monkeypatch.setattr("shadow_bot.services.archive.os.close", lambda _fd: None)

    run_dir = archive._allocate_run_dir(
        missing_root,
        "Guild",
        42,
        datetime(2026, 12, 23, 17, 44, tzinfo=UTC),
    )

    assert seen_root_exists == [True]
    assert missing_root.is_dir()
    assert run_dir.is_dir()


async def test_channel_media_downloads_run_concurrently_and_respect_bound(bot):
    channel = text_channel(10)
    count = 14
    messages = []
    payloads: dict[str, bytes] = {}
    for idx in range(count):
        url = f"https://cdn.discordapp.com/attachments/story/scene-{idx}.png"
        payload = f"payload-{idx}".encode()
        payloads[url] = payload
        msg = bot_message(channel, content=f"Line {idx}", url=url)
        msg.id = 1000 + idx
        msg.attachments[0].id = 2000 + idx
        msg.attachments[0].filename = f"scene-{idx}.png"
        msg.attachments[0].size = len(payload)
        messages.append(msg)

    channel.history.side_effect = lambda **_: stream(*messages)

    in_flight = 0
    max_in_flight = 0
    batch_full = asyncio.Event()

    class _ConcurrentGetContext:
        def __init__(self, url: str) -> None:
            self._url = url
            self._entered = False

        async def __aenter__(self):
            nonlocal in_flight, max_in_flight
            self._entered = True
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight == archive.MEDIA_DOWNLOAD_CONCURRENCY:
                batch_full.set()
            await asyncio.wait_for(batch_full.wait(), timeout=5)
            data = payloads[self._url]
            return SimpleNamespace(
                status=200,
                content_length=len(data),
                content=SimpleNamespace(iter_chunked=lambda _size, data=data: stream(data)),
            )

        async def __aexit__(self, *_exc):
            nonlocal in_flight
            if self._entered:
                in_flight -= 1

    bot.http_session.get.side_effect = lambda url, **_opts: _ConcurrentGetContext(url)

    result = await ArchiveService(bot).archive_channel(
        guild_with(channel),
        channel,
        requested_by_user_id=OWNER_ID,
    )

    assert 1 < max_in_flight <= archive.MEDIA_DOWNLOAD_CONCURRENCY
    assert max_in_flight == archive.MEDIA_DOWNLOAD_CONCURRENCY
    assert result.manifest.total_media_downloaded == count
    assert result.manifest.total_media_failed == 0

    (record,) = result.manifest.channels
    raw = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    assert len(raw["messages"]) == count
    for idx, saved in enumerate(raw["messages"]):
        (att,) = saved["attachments"]
        expected_rel = f"{channel.id}/{1000 + idx}_0_scene-{idx}.png"
        assert att["local_path"] == expected_rel
        assert att["download_error"] is None
        assert (
            result.output_dir / "media" / expected_rel
        ).read_bytes() == f"payload-{idx}".encode()


async def test_media_write_chunk_coarsening_reduces_executor_calls(bot, tmp_path, monkeypatch):
    chunk_count = 20
    chunks = tuple(bytes([idx]) * archive.MEDIA_CHUNK_SIZE for idx in range(chunk_count))
    expected_bytes = b"".join(chunks)
    bot.http_session = http_session(content_length=len(expected_bytes), chunks=chunks)

    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor
    write_sizes: list[int] = []

    def tracking_executor(executor, callback, *args):
        if callback.__name__ == "_write_chunk":
            write_sizes.append(len(args[1]))
        return real_run_in_executor(executor, callback, *args)

    monkeypatch.setattr(loop, "run_in_executor", tracking_executor)
    root = tmp_path / "media"
    root.mkdir()
    target = root / "large.bin"

    success, error = await ArchiveService(bot)._download_media_file(CDN_URL, target, root)

    assert success is True
    assert error is None
    assert len(write_sizes) <= 3
    assert write_sizes == [
        archive.MEDIA_WRITE_BUFFER_BYTES,
        archive.MEDIA_WRITE_BUFFER_BYTES,
        len(expected_bytes) - 2 * archive.MEDIA_WRITE_BUFFER_BYTES,
    ]
    assert target.read_bytes() == expected_bytes


async def test_cancelling_channel_archive_during_concurrent_media_downloads_cleans_up(
    bot, tmp_path, monkeypatch
):
    channel = text_channel(10)
    count = 10
    messages = []
    for idx in range(count):
        url = f"https://cdn.discordapp.com/attachments/story/cancel-{idx}.png"
        msg = bot_message(channel, content=f"Line {idx}", url=url)
        msg.id = 3000 + idx
        msg.attachments[0].id = 4000 + idx
        msg.attachments[0].filename = f"cancel-{idx}.png"
        messages.append(msg)

    channel.history.side_effect = lambda **_: stream(*messages)

    open_file = archive._open_file_contained
    handles: list = []

    def track_open(*args, **kwargs):
        fh = open_file(*args, **kwargs)
        handles.append(fh)
        return fh

    monkeypatch.setattr(archive, "_open_file_contained", track_open)

    started = 0
    entered_count = 0
    exited_count = 0
    enough_started = asyncio.Event()
    release = asyncio.Event()

    async def stalled_body(_size):
        nonlocal started
        yield b"partial-data"
        started += 1
        if started == archive.MEDIA_DOWNLOAD_CONCURRENCY:
            enough_started.set()
        await release.wait()

    class _StalledGetContext:
        async def __aenter__(self):
            nonlocal entered_count
            entered_count += 1
            return SimpleNamespace(
                status=200,
                content_length=12,
                content=SimpleNamespace(iter_chunked=stalled_body),
            )

        async def __aexit__(self, *_exc):
            nonlocal exited_count
            exited_count += 1

    bot.http_session.get.side_effect = lambda _url, **_opts: _StalledGetContext()
    guild = guild_with(channel)
    service = ArchiveService(bot)
    task = asyncio.create_task(
        service.archive_channel(guild, channel, requested_by_user_id=OWNER_ID)
    )
    try:
        await asyncio.wait_for(enough_started.wait(), timeout=5)
        assert len(handles) == archive.MEDIA_DOWNLOAD_CONCURRENCY
        assert all(not fh.closed for fh in handles)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        assert all(fh.closed for fh in handles)
        assert exited_count == entered_count
        assert not service.is_running(guild.id)
        media_files = [p for p in tmp_path.rglob("*") if p.is_file() and "media" in p.parts]
        assert media_files == []
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for fh in handles:
            if not fh.closed:
                fh.close()


async def test_archive_isolates_network_and_os_errors_in_history_and_threads(bot):
    client_err_ch, os_err_ch, healthy = [text_channel(idx) for idx in (1, 2, 3)]
    client_err_ch.history.side_effect = lambda **_: stream(aiohttp.ClientConnectionError("drop"))
    os_err_ch.history.side_effect = lambda **_: stream(OSError("socket reset"))

    def flaky_threads(*, limit, private):
        if private:
            return stream(aiohttp.ClientError("thread blip"))
        return stream(OSError("thread io"))

    healthy.archived_threads.side_effect = flaky_threads
    healthy.history.side_effect = lambda **_: stream(bot_message(healthy))

    result = await ArchiveService(bot).archive_guild(
        guild_with(client_err_ch, os_err_ch, healthy),
        requested_by_user_id=OWNER_ID,
    )

    assert [rec.channel_id for rec in result.manifest.channels] == [healthy.id]
    reasons = [sk.reason for sk in result.manifest.skipped]
    assert any("drop" in reason for reason in reasons)
    assert any("socket reset" in reason for reason in reasons)
    assert any("thread blip" in reason for reason in reasons)
    assert any("thread io" in reason for reason in reasons)
    assert result.manifest_path.is_file()
    assert result.readme_path.is_file()


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientConnectionError("blip"),
        OSError("network down"),
        TimeoutError("timed out"),
    ],
)
async def test_progress_and_completion_delivery_ignore_network_errors(bot, exc):
    cog = ArchiveCog(bot)
    interaction = interaction_for(OWNER_ID)
    progress_cb = cog._make_progress_callback(interaction)
    interaction.edit_original_response.side_effect = exc

    await progress_cb(
        archive.ArchiveProgress(
            channels_done=1,
            channels_total=2,
            current_channel="#scene-1",
            messages_archived=1,
            media_downloaded=0,
            media_failed=0,
        )
    )

    interaction.followup.send.side_effect = exc
    interaction.user.send.side_effect = exc
    embed = discord.Embed(title="Done")
    await cog._send_completion_embed(interaction, embed)

    interaction.edit_original_response.assert_awaited()
    interaction.followup.send.assert_awaited_once_with(embed=embed, ephemeral=True)
    interaction.user.send.assert_awaited_once_with(embed=embed)


@pytest.mark.parametrize(
    "url",
    [
        "https://[bad/x.png",
        "https://cdn.discordapp.com:8443/x.png",
        "https://cdn.discordapp.com:bad/x.png",
    ],
)
async def test_malformed_and_non_standard_port_urls_rejected_cleanly(bot, url):
    assert archive._is_allowed_media_url(url) is False
    assert isinstance(_md_external_url(url), str)

    channel = text_channel(10)
    message = bot_message(channel, url=url)
    message.embeds.append(
        discord.Embed(title="Bad Link", url=url).set_image(url=url).set_thumbnail(url=url)
    )
    channel.history.side_effect = lambda **_: stream(message)

    result = await ArchiveService(bot).archive_channel(
        guild_with(channel),
        channel,
        requested_by_user_id=OWNER_ID,
    )

    bot.http_session.get.assert_not_called()
    assert result.manifest.total_messages == 1
    assert result.manifest.total_media_failed == 1
    (record,) = result.manifest.channels
    raw = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    assert "Disallowed" in raw["messages"][0]["attachments"][0]["download_error"]
    assert (result.output_dir / record.markdown_relpath).is_file()


async def test_forwarded_message_snapshots_and_poll_are_exported_and_rendered(bot):
    channel = text_channel(10)
    snap_url = "https://cdn.discordapp.com/attachments/story/forwarded.png"
    snap_sticker_url = "https://media.discordapp.net/stickers/99.png"
    snap_attachment = SimpleNamespace(
        id=901,
        filename="forwarded.png",
        content_type="image/png",
        size=9,
        url=snap_url,
    )
    snap_embed = discord.Embed(title="Forwarded Map", description="Hidden vault")
    snap_sticker = SimpleNamespace(
        id=99,
        name="Clue",
        format=SimpleNamespace(name="png"),
        url=snap_sticker_url,
    )
    snapshot = SimpleNamespace(
        content="OOC: forward note\nSecret orders inside.",
        created_at=NOW - timedelta(hours=1),
        edited_at=None,
        type=discord.MessageType.default,
        flags=discord.MessageFlags(suppress_embeds=True),
        attachments=[snap_attachment],
        embeds=[snap_embed],
        stickers=[snap_sticker],
    )
    poll = SimpleNamespace(
        question="Where to next?",
        multiple=False,
        expires_at=NOW + timedelta(days=1),
        total_votes=3,
        is_finalized=lambda: True,
        answers=[
            SimpleNamespace(id=1, text="North Gate", emoji="🛡️", vote_count=2, victor=True),
            SimpleNamespace(id=2, text="Harbor", emoji=None, vote_count=1, victor=False),
        ],
    )
    msg = SimpleNamespace(
        id=600,
        channel=channel,
        created_at=NOW,
        edited_at=None,
        author=SimpleNamespace(id=12, name="writer", display_name="Narrator", bot=False),
        webhook_id=None,
        content="OOC: only ooc wrapper",
        pinned=False,
        type=discord.MessageType.default,
        flags=discord.MessageFlags(),
        reference=None,
        attachments=[],
        embeds=[],
        stickers=[],
        reactions=[],
        message_snapshots=[snapshot],
        poll=poll,
    )
    channel.history.side_effect = lambda **_: stream(msg)
    sessions = {
        snap_url: http_session(content_length=9, chunks=(b"forwarded",)),
        snap_sticker_url: http_session(content_length=7, chunks=(b"sticker",)),
    }
    bot.http_session.get.side_effect = lambda url, **opts: sessions[url].get(url, **opts)

    result = await ArchiveService(bot).archive_channel(
        guild_with(channel),
        channel,
        requested_by_user_id=OWNER_ID,
        filter_ooc=True,
    )

    assert result.manifest.total_media_downloaded == 2
    assert result.manifest.total_media_failed == 0
    (record,) = result.manifest.channels
    raw = json.loads((result.output_dir / record.json_relpath).read_text(encoding="utf-8"))
    (saved_msg,) = raw["messages"]
    (saved_snap,) = saved_msg["message_snapshots"]
    assert saved_snap["content"] == snapshot.content
    assert saved_snap["flags"] == snapshot.flags.value
    assert saved_snap["attachments"][0]["local_path"] is not None
    assert (
        result.output_dir / "media" / saved_snap["attachments"][0]["local_path"]
    ).read_bytes() == b"forwarded"
    assert saved_snap["stickers"][0]["local_path"] is not None
    assert (
        result.output_dir / "media" / saved_snap["stickers"][0]["local_path"]
    ).read_bytes() == b"sticker"

    saved_poll = saved_msg["poll"]
    assert saved_poll["question"] == "Where to next?"
    assert saved_poll["finalized"] is True
    assert saved_poll["total_votes"] == 3
    assert saved_poll["answers"][0] == {
        "id": 1,
        "text": "North Gate",
        "emoji": "🛡️",
        "vote_count": 2,
        "victor": True,
    }

    markdown = (result.output_dir / record.markdown_relpath).read_text(encoding="utf-8")
    assert "OOC: only ooc wrapper" not in markdown
    assert "OOC: forward note" not in markdown
    assert "**Forwarded message**" in markdown
    assert "Secret orders inside." in markdown
    assert "![forwarded.png]" in markdown
    assert "**Forwarded Map**" in markdown
    assert "![Sticker: Clue]" in markdown
    assert "**Poll:** Where to next?" in markdown
    assert "Finalized" in markdown
    assert "🛡️ North Gate: 2 votes (winner)" in markdown
    assert "Harbor: 1 vote" in markdown


def test_filter_ooc_preserves_snapshot_only_and_poll_only_messages():
    snap_msg = story_message(
        1,
        content="OOC: wrapper",
        snapshots=(ArchivedMessageSnapshot(content="Forwarded text"),),
    )
    poll_msg = story_message(
        2,
        content="OOC: vote please",
        poll=ArchivedPoll(
            question="Ready?",
            answers=(ArchivedPollAnswer(id=1, text="Yes", vote_count=1, victor=True),),
            total_votes=1,
            finalized=False,
        ),
    )
    rendered = render_story([snap_msg, poll_msg], filter_ooc=True)
    assert "Forwarded text" in rendered
    assert "Ready?" in rendered
    assert "OOC:" not in rendered


async def test_run_media_downloads_spawns_bounded_worker_tasks(bot, tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    service = ArchiveService(bot)
    jobs = [
        archive._MediaDownloadJob(
            url=f"https://cdn.discordapp.com/attachments/story/f{idx}.png",
            target_path=root / f"f{idx}.png",
            rel_path=f"10/f{idx}.png",
            key=(idx, "attachment", 0),
        )
        for idx in range(20)
    ]
    created_tasks = 0
    real_create_task = asyncio.create_task

    def counting_create_task(coro, *args, **kwargs):
        nonlocal created_tasks
        created_tasks += 1
        return real_create_task(coro, *args, **kwargs)

    seen_timeouts: list[aiohttp.ClientTimeout] = []
    real_get = bot.http_session.get

    def capture_get(url, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return real_get(url, **kwargs)

    bot.http_session.get = MagicMock(side_effect=capture_get)
    monkeypatch.setattr(archive.asyncio, "create_task", counting_create_task)

    results = await service._run_media_downloads(
        jobs,
        media_root=root,
        output_root=root,
        boundary_resolved=root.resolve(),
        prevalidated_dir=root,
    )

    assert created_tasks == archive.MEDIA_DOWNLOAD_CONCURRENCY
    assert len(results) == len(jobs)
    assert all(ok for ok, _err in results)
    assert seen_timeouts
    assert seen_timeouts[0].total == archive.MEDIA_DOWNLOAD_TOTAL_TIMEOUT_SECONDS
    assert seen_timeouts[0].sock_connect == archive.MEDIA_SOCK_CONNECT_TIMEOUT_SECONDS
    assert seen_timeouts[0].sock_read == archive.MEDIA_SOCK_READ_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://user:pass@cdn.discordapp.com/attachments/story/pic.png",
        "https://user@media.discordapp.net/attachments/story/pic.png",
        "https://\u3002:b@cdn.discordapp.com/x.png",
    ],
)
async def test_media_url_rejects_userinfo_and_does_not_abort(bot, bad_url):
    assert archive._is_allowed_media_url(bad_url) is False
    channel = text_channel(10)
    msg = bot_message(channel, content="Forwarded embed", url=bad_url)
    msg.embeds = [discord.Embed(title="Crafted").set_image(url=bad_url)]
    channel.history.side_effect = lambda **_: stream(msg)

    result = await ArchiveService(bot).archive_guild(
        guild_with(channel),
        requested_by_user_id=OWNER_ID,
    )

    bot.http_session.get.assert_not_called()
    assert result.manifest_path.is_file()
    assert result.readme_path.is_file()
    assert result.manifest.total_media_failed == 1


async def test_download_media_file_handles_value_error_without_aborting(bot, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    bot.http_session.get.side_effect = UnicodeEncodeError("ascii", "\u3002", 0, 1, "not ascii")

    ok, err = await ArchiveService(bot)._download_media_file(CDN_URL, root / "pic.png", root)

    assert ok is False
    assert err is not None
    assert not (root / "pic.png").exists()


def test_forwarded_message_with_reference_hides_reply_header():
    forwarded = story_message(
        10,
        content="",
        reply_to_message_id=999,
        snapshots=(ArchivedMessageSnapshot(content="Original forwarded text"),),
    )
    rendered = render_story([forwarded])
    assert "**Forwarded message:**" in rendered
    assert "Original forwarded text" in rendered
    assert "Replying to message" not in rendered
