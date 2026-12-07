"""Unit tests for Never Have I Ever (`/nhie`), Truth or Dare (`/truthordare`),
and `/flavor` integration."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from shadow_bot.cogs.flavor import FlavorCog
from shadow_bot.cogs.party_games import (
    MAX_EMBED_DESCRIPTION,
    NhieView,
    PartyGamesCog,
    TodPickerView,
    TodPromptView,
    _nhie_embed,
    _tod_prompt_embed,
    is_nsfw_channel,
)
from shadow_bot.domain.narration import (
    FLAVOR_SECTIONS,
    SECTION_PLACEHOLDERS,
    NarrationError,
    NarrationLibrary,
    validate_flavor_line,
)
from shadow_bot.domain.party_games import (
    NHIE_CATEGORY,
    TOD_CATEGORY,
    NhieVoteState,
    PartyGameError,
    PartyPromptDeck,
    Rating,
    TodChoice,
    load_party_prompts,
    nhie_outcomes,
    tod_outcome,
)

# --- Bundled prompt library & overlay ----------------------------------------


def test_packaged_party_prompts_load_all_six_sections() -> None:
    prompts = load_party_prompts(None)
    expected = {
        ("nhie", "mild"),
        ("nhie", "spicy"),
        ("truthordare", "truth"),
        ("truthordare", "dare"),
        ("truthordare", "spicy_truth"),
        ("truthordare", "spicy_dare"),
    }
    assert expected <= set(prompts)
    for key in expected:
        assert len(prompts[key]) >= 15, f"{key} should ship plenty of prompts"
        assert key in SECTION_PLACEHOLDERS
        assert key[1] in FLAVOR_SECTIONS[key[0]]


def test_load_party_prompts_overlays_events_dir_and_survives_bad_files(tmp_path) -> None:
    (tmp_path / "nhie.md").write_text("[nhie.mild]\nCustom mild prompt.\n", encoding="utf-8")
    overlaid = load_party_prompts(tmp_path)
    assert overlaid[("nhie", "mild")] == ["Custom mild prompt."]
    # Untouched sections stay intact from packaged defaults.
    assert len(overlaid[("nhie", "spicy")]) >= 15
    assert len(overlaid[("truthordare", "truth")]) >= 15

    # Broken override file falls back cleanly to packaged defaults.
    (tmp_path / "nhie.md").write_text("stray text without header\n", encoding="utf-8")
    recovered = load_party_prompts(tmp_path)
    assert len(recovered[("nhie", "mild")]) >= 15


# --- NSFW gating & outcome resolution ----------------------------------------


def test_nhie_outcomes_enforces_nsfw_gate() -> None:
    assert nhie_outcomes(Rating.MILD, channel_is_nsfw=False) == ("mild",)
    assert nhie_outcomes(Rating.ANY, channel_is_nsfw=False) == ("mild",)
    assert nhie_outcomes(Rating.ANY, channel_is_nsfw=True) == ("mild", "spicy")
    assert nhie_outcomes(Rating.SPICY, channel_is_nsfw=True) == ("spicy",)

    with pytest.raises(PartyGameError, match="NSFW"):
        nhie_outcomes(Rating.SPICY, channel_is_nsfw=False)


def test_tod_outcome_enforces_nsfw_and_resolves_random() -> None:
    rng = random.Random(42)
    assert tod_outcome(TodChoice.TRUTH, Rating.MILD, channel_is_nsfw=False, rng=rng) == (
        "truth",
        ("truth",),
    )
    assert tod_outcome(TodChoice.DARE, Rating.ANY, channel_is_nsfw=False, rng=rng) == (
        "dare",
        ("dare",),
    )
    assert tod_outcome(TodChoice.DARE, Rating.ANY, channel_is_nsfw=True, rng=rng) == (
        "dare",
        ("dare", "spicy_dare"),
    )
    assert tod_outcome(TodChoice.TRUTH, Rating.SPICY, channel_is_nsfw=True, rng=rng) == (
        "truth",
        ("spicy_truth",),
    )

    with pytest.raises(PartyGameError, match="NSFW"):
        tod_outcome(TodChoice.RANDOM, Rating.SPICY, channel_is_nsfw=False, rng=rng)

    seen_kinds = {
        tod_outcome(TodChoice.RANDOM, Rating.MILD, channel_is_nsfw=False, rng=rng)[0]
        for _ in range(25)
    }
    assert seen_kinds == {"truth", "dare"}


def test_is_nsfw_channel_checks_channel_and_thread_parent() -> None:
    assert is_nsfw_channel(None) is False
    assert is_nsfw_channel(SimpleNamespace(is_nsfw=lambda: True)) is True
    assert is_nsfw_channel(SimpleNamespace(is_nsfw=lambda: False)) is False
    # Thread whose parent channel is NSFW:
    thread = SimpleNamespace(parent=SimpleNamespace(is_nsfw=lambda: True))
    assert is_nsfw_channel(thread) is True


# --- Vote state & non-repeating prompt deck ----------------------------------


def test_nhie_vote_state_toggle_switch_and_truncation() -> None:
    state = NhieVoteState()
    assert state.vote(1, had=True) == "have"
    assert state.have_ids == {1} and state.never_ids == set()

    # Switching sides removes from previous bucket.
    assert state.vote(1, had=False) == "never"
    assert state.have_ids == set() and state.never_ids == {1}

    # Clicking the same button again clears the vote.
    assert state.vote(1, had=False) == "cleared"
    assert state.have_ids == set() and state.never_ids == set()

    many = set(range(1, 21))
    formatted = state.format_voters(many, max_shown=5)
    assert "+15 more" in formatted


def test_party_prompt_deck_draws_without_replacement_and_prefers_overrides() -> None:
    lib = NarrationLibrary(
        defaults={
            ("nhie", "mild"): ["m1", "m2"],
            ("nhie", "spicy"): ["s1"],
        },
        overrides={("nhie", "mild"): ["custom1", "custom2"]},
    )
    deck = PartyPromptDeck(rng=random.Random(3))
    first_pass = [deck.draw(lib, NHIE_CATEGORY, ("mild", "spicy")) for _ in range(3)]
    assert sorted(first_pass) == ["custom1", "custom2", "s1"]

    # Subsequent draws wrap without repeating the immediately previous line.
    for seed in range(20):
        d = PartyPromptDeck(rng=random.Random(seed))
        seq = [d.draw(lib, NHIE_CATEGORY, ("mild", "spicy")) for _ in range(9)]
        for prev, curr in zip(seq, seq[1:], strict=False):
            assert prev != curr


# --- /flavor validation for party categories ---------------------------------


def test_flavor_validation_supports_nhie_and_truthordare() -> None:
    assert validate_flavor_line("nhie", "mild", "Never have I ever eaten raw pasta.") == (
        "Never have I ever eaten raw pasta."
    )
    with pytest.raises(NarrationError, match="does not use any placeholders"):
        validate_flavor_line("nhie", "mild", "Never have I ever met {user}.")

    assert validate_flavor_line("truthordare", "dare", "{user} must sing a chorus.") == (
        "{user} must sing a chorus."
    )
    with pytest.raises(NarrationError, match="Unknown placeholder"):
        validate_flavor_line("truthordare", "truth", "{user} tell {mystery} a secret.")


# --- PartyGamesCog & interactive views ---------------------------------------


def _make_bot():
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

    return SimpleNamespace(
        settings=SimpleNamespace(bot_owner_ids=frozenset({999})),
        database=SimpleNamespace(sessions=_Sessions()),
        narration_defaults={},
        party_defaults=load_party_prompts(None),
    )


def test_party_games_cog_registers_both_commands() -> None:
    cog = PartyGamesCog(_make_bot())  # type: ignore[arg-type]
    assert {c.name for c in cog.get_app_commands()} == {"nhie", "truthordare"}


@pytest.mark.asyncio
async def test_nhie_command_blocks_spicy_in_sfw_and_votes_in_view() -> None:
    bot = _make_bot()
    cog = PartyGamesCog(bot)  # type: ignore[arg-type]
    sfw_channel = SimpleNamespace(is_nsfw=lambda: False)
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, display_name="Alice", mention="<@50>"),
        guild_id=100,
        channel=sfw_channel,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )

    await cog.nhie.callback(
        cog, ix, rating=discord.app_commands.Choice(name="Spicy", value="spicy")
    )
    assert "NSFW" in ix.response.send_message.await_args.args[0]
    assert ix.response.send_message.await_args.kwargs["ephemeral"] is True

    ix.response.send_message.reset_mock()
    with patch(
        "shadow_bot.cogs.party_games.narration_db.flavor_overrides", AsyncMock(return_value={})
    ):
        await cog.nhie.callback(cog, ix)

    kwargs = ix.response.send_message.await_args.kwargs
    view = kwargs["view"]
    assert isinstance(view, NhieView)
    assert kwargs["embed"].title == "Never Have I Ever..."

    # Vote via view button updates tally in place.
    await view.i_have.callback(ix)
    assert 50 in view.state.have_ids
    ix.response.edit_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_truthordare_picker_locks_to_target_and_resolves_prompt() -> None:
    bot = _make_bot()
    cog = PartyGamesCog(bot)  # type: ignore[arg-type]
    target = SimpleNamespace(id=60, display_name="Bob", mention="<@60>", bot=False)
    intruder = SimpleNamespace(id=99, display_name="Eve", mention="<@99>", bot=False)
    channel = SimpleNamespace(is_nsfw=lambda: False)

    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, display_name="Alice", mention="<@50>", bot=False),
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    await cog.truthordare.callback(cog, ix, member=target)
    picker = ix.response.send_message.await_args.kwargs["view"]
    assert isinstance(picker, TodPickerView)

    # Another user cannot pick for Bob.
    intruder_ix = SimpleNamespace(
        user=intruder,
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    assert await picker.interaction_check(intruder_ix) is False
    assert "Only Bob" in intruder_ix.response.send_message.await_args.args[0]

    # Bob picks Dare -> transitions to TodPromptView.
    bob_ix = SimpleNamespace(
        user=target,
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )
    with patch(
        "shadow_bot.cogs.party_games.narration_db.flavor_overrides", AsyncMock(return_value={})
    ):
        await picker.pick_dare.callback(bob_ix)

    edit_kwargs = bob_ix.response.edit_message.await_args.kwargs
    assert isinstance(edit_kwargs["view"], TodPromptView)
    assert edit_kwargs["embed"].title == "Dare 🔥"
    assert "<@60>" in edit_kwargs["embed"].description

    # Done button disables Done/Skip and records completion.
    prompt_view = edit_kwargs["view"]
    await prompt_view.mark_done.callback(bob_ix)
    assert prompt_view.mark_done.disabled is True
    assert prompt_view.mark_skip.disabled is True


@pytest.mark.asyncio
async def test_flavor_placeholders_handles_nhie_no_placeholders() -> None:
    bot = _make_bot()
    cog = FlavorCog(bot)  # type: ignore[arg-type]
    owner = SimpleNamespace(id=1, roles=[])
    ix = SimpleNamespace(
        user=owner,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    settings = SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
        game_name="Hungry Games",
    )
    with patch("shadow_bot.cogs.flavor.economy.get_settings", AsyncMock(return_value=settings)):
        await cog.placeholders.callback(
            cog,
            ix,
            category=discord.app_commands.Choice(name="nhie", value="nhie"),
            outcome="mild",
        )
    embed = ix.response.send_message.await_args.kwargs["embed"]
    assert "no `{placeholders}`" in embed.description
    assert TOD_CATEGORY == "truthordare"


# --- Sol 6.2 regression tests ------------------------------------------------


def test_invalid_utf8_and_header_only_override_preserve_sibling_and_defaults(tmp_path) -> None:
    # Invalid UTF-8 in nhie.md must not crash startup or drop a valid truthordare.md override.
    (tmp_path / "nhie.md").write_bytes(b"\xff\xfe\x00invalid utf-8")
    (tmp_path / "truthordare.md").write_text(
        "[truthordare.truth]\nCustom sibling truth.\n[truthordare.dare]\n",
        encoding="utf-8",
    )
    loaded = load_party_prompts(tmp_path)
    assert len(loaded[("nhie", "mild")]) >= 15
    assert loaded[("truthordare", "truth")] == ["Custom sibling truth."]
    # Header-only [truthordare.dare] keeps packaged defaults instead of emptying the section.
    assert len(loaded[("truthordare", "dare")]) >= 15


@pytest.mark.asyncio
async def test_channel_flip_to_sfw_mid_draw_blocks_spicy_post() -> None:
    bot = _make_bot()
    cog = PartyGamesCog(bot)  # type: ignore[arg-type]
    nsfw_flag = {"value": True}
    channel = SimpleNamespace(is_nsfw=lambda: nsfw_flag["value"])
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, display_name="Alice", mention="<@50>"),
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    async def _flip_during_db_read(*_args, **_kwargs):
        nsfw_flag["value"] = False
        return {}

    with patch(
        "shadow_bot.cogs.party_games.narration_db.flavor_overrides",
        side_effect=_flip_during_db_read,
    ):
        await cog.nhie.callback(
            cog, ix, rating=discord.app_commands.Choice(name="Spicy", value="spicy")
        )

    assert "no longer age-restricted" in ix.response.send_message.await_args.args[0]
    assert ix.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
async def test_concurrent_nhie_votes_and_picker_and_done_skip_serialize() -> None:
    bot = _make_bot()
    cog = PartyGamesCog(bot)  # type: ignore[arg-type]
    channel = SimpleNamespace(is_nsfw=lambda: False)

    # 1. Two concurrent NHIE votes serialize so the last visible edit has both votes.
    view = NhieView(cog, guild_id=100, rating=Rating.MILD, prompt="Test")
    observed_counts: list[int] = []

    async def _slow_edit(*, embed, view):
        await asyncio.sleep(0.01)
        observed_counts.append(int(embed.fields[0].name.split("(")[1].rstrip(")")))

    ix1 = SimpleNamespace(
        user=SimpleNamespace(id=1),
        channel=channel,
        response=SimpleNamespace(edit_message=_slow_edit, send_message=AsyncMock()),
    )
    ix2 = SimpleNamespace(
        user=SimpleNamespace(id=2),
        channel=channel,
        response=SimpleNamespace(edit_message=_slow_edit, send_message=AsyncMock()),
    )
    await asyncio.gather(view.i_have.callback(ix1), view.i_have.callback(ix2))
    assert observed_counts == [1, 2]

    # 2. Competing TodPickerView clicks only draw and edit once.
    target = SimpleNamespace(id=60, display_name="Bob", mention="<@60>", bot=False)
    picker = TodPickerView(cog, guild_id=100, target=target, rating=Rating.MILD)
    edit_mock = AsyncMock()
    reject_mock = AsyncMock()
    bob_ix = SimpleNamespace(
        user=target,
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(edit_message=edit_mock, send_message=reject_mock),
    )
    with patch(
        "shadow_bot.cogs.party_games.narration_db.flavor_overrides", AsyncMock(return_value={})
    ):
        await asyncio.gather(picker.pick_truth.callback(bob_ix), picker.pick_dare.callback(bob_ix))
    assert edit_mock.await_count == 1
    assert reject_mock.await_count == 1

    # 3. Competing Done and Skip clicks only resolve once.
    prompt_view = TodPromptView(
        cog,
        guild_id=100,
        target=target,
        rating=Rating.MILD,
        kind="dare",
        prompt="Do 10 push-ups",
    )
    p_edit = AsyncMock()
    p_reject = AsyncMock()
    p_ix = SimpleNamespace(
        user=target,
        guild_id=100,
        channel=channel,
        response=SimpleNamespace(edit_message=p_edit, send_message=p_reject),
    )
    await asyncio.gather(prompt_view.mark_done.callback(p_ix), prompt_view.mark_skip.callback(p_ix))
    assert p_edit.await_count == 1
    assert p_reject.await_count == 1


def test_oversized_prompts_stay_under_discord_embed_description_limit() -> None:
    huge = "A" * 5_000
    nhie_emb = _nhie_embed(huge, Rating.MILD, NhieVoteState())
    tod_emb = _tod_prompt_embed(
        kind="dare", prompt=huge, rating=Rating.MILD, target_mention="<@1234567890>"
    )
    assert len(nhie_emb.description or "") <= MAX_EMBED_DESCRIPTION
    assert len(tod_emb.description or "") <= MAX_EMBED_DESCRIPTION


@pytest.mark.asyncio
async def test_view_timeout_disables_all_buttons() -> None:
    bot = _make_bot()
    cog = PartyGamesCog(bot)  # type: ignore[arg-type]
    view = NhieView(cog, guild_id=100, rating=Rating.MILD, prompt="Test")
    msg = SimpleNamespace(edit=AsyncMock())
    view.message = msg  # type: ignore[assignment]
    await view.on_timeout()
    assert all(child.disabled for child in view.children if isinstance(child, discord.ui.Button))
    msg.edit.assert_awaited_once_with(view=view)
