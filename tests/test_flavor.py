from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

from shadow_bot.cogs.flavor import FlavorCog
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.narration import (
    FLAVOR_SECTIONS,
    MAX_FLAVOR_LINE_LENGTH,
    SECTION_PLACEHOLDERS,
    NarrationError,
    load_event_library,
    preview_flavor_line,
    validate_flavor_line,
    validate_flavor_section,
)

STYLE = CurrencyStyle(symbol="🪙", singular="Wisp", plural="Wisps")


# --- Section registry consistency -------------------------------------------


def test_flavor_sections_and_placeholders_agree_with_packaged_library() -> None:
    declared = {(cat, out) for cat, outcomes in FLAVOR_SECTIONS.items() for out in outcomes}
    assert declared == set(SECTION_PLACEHOLDERS)
    packaged = set(load_event_library(None))
    assert packaged <= declared


# --- Validation & previews --------------------------------------------------


def test_validate_flavor_section_normalises_and_rejects_invalid() -> None:
    assert validate_flavor_section("WORK", "Success") == ("work", "success")
    assert validate_flavor_section("hungrygames", "forfeit_kill") == (
        "hungrygames",
        "forfeit_kill",
    )

    with pytest.raises(NarrationError, match="Unknown category"):
        validate_flavor_section("roulette", "win")

    with pytest.raises(NarrationError, match="Unknown outcome"):
        validate_flavor_section("work", "empty")


def test_validate_flavor_line_accepts_valid_and_plain_lines() -> None:
    assert (
        validate_flavor_line("work", "success", "  {user} earned {amount} in {currency}!  ")
        == "{user} earned {amount} in {currency}!"
    )
    assert validate_flavor_line("crime", "failure", "Busted by the guard.") == (
        "Busted by the guard."
    )


def test_validate_flavor_line_rejects_empty_multiline_overlong_and_unknown_placeholders() -> None:
    with pytest.raises(NarrationError, match="empty"):
        validate_flavor_line("work", "success", "   ")

    with pytest.raises(NarrationError, match="single line"):
        validate_flavor_line("work", "success", "Line one\nLine two")

    with pytest.raises(NarrationError, match="or fewer"):
        validate_flavor_line("work", "success", "x" * (MAX_FLAVOR_LINE_LENGTH + 1))

    with pytest.raises(NarrationError, match=r"\{amout\}"):
        validate_flavor_line("work", "success", "{user} made {amout}.")

    with pytest.raises(NarrationError, match=r"\{amount\}"):
        # steal.empty does not supply {amount}
        validate_flavor_line("steal", "empty", "{user} checked {target} for {amount}.")


def test_preview_flavor_line_renders_section_specific_values() -> None:
    work = preview_flavor_line("work", "success", "{user} made {amount} ({currency}).", STYLE)
    assert work == "Alex made 🪙 250 Wisps (Wisps)."

    steal = preview_flavor_line("steal", "empty", "{user} found {target} broke.", STYLE)
    assert steal == "Alex found Morgan broke."

    kill = preview_flavor_line("hungrygames", "kill", "{killer} outsmarted {victim}.", STYLE)
    assert kill == "Alex outsmarted Morgan."

    winner = preview_flavor_line(
        "hungrygames",
        "winner",
        "{winner} conquered {game} for {pot}!",
        STYLE,
        game_name="Crimson Fields",
    )
    assert winner == "Alex conquered Crimson Fields for 🪙 1,500 Wisps!"


# --- Cog wiring & command behaviour -----------------------------------------


def _make_bot(defaults: dict[tuple[str, str], list[str]] | None = None):
    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(flush=AsyncMock())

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
        narration_defaults=defaults or {("work", "success"): ["default line"]},
    )


def _settings():
    return SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="Wisp",
        currency_name_plural="Wisps",
        game_name="Hungry Games",
    )


def test_flavor_cog_registers_admin_group_and_subcommands() -> None:
    cog = FlavorCog(_make_bot())  # type: ignore[arg-type]
    (group,) = cog.get_app_commands()
    assert group.name == "flavor"
    assert group.default_permissions == discord.Permissions(administrator=True)
    assert {cmd.name for cmd in group.commands} == {
        "add",
        "list",
        "remove",
        "reset",
        "placeholders",
    }


@pytest.mark.asyncio
async def test_outcome_autocomplete_filters_by_selected_category() -> None:
    cog = FlavorCog(_make_bot())  # type: ignore[arg-type]
    interaction = SimpleNamespace(namespace=SimpleNamespace(category="steal"))
    choices = await cog._outcome_autocomplete(interaction, "")
    assert [c.value for c in choices] == ["success", "failure", "empty"]

    hg_interaction = SimpleNamespace(namespace=SimpleNamespace(category="hungrygames"))
    forfeits = await cog._outcome_autocomplete(hg_interaction, "forfeit")
    assert [c.value for c in forfeits] == ["forfeit_kill", "forfeit_death"]


@pytest.mark.asyncio
async def test_non_admin_is_rejected_by_flavor_add() -> None:
    cog = FlavorCog(_make_bot())  # type: ignore[arg-type]
    caller = SimpleNamespace(id=10, guild_permissions=SimpleNamespace(administrator=False))
    interaction = SimpleNamespace(
        user=caller,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    await cog.add.callback(
        cog,
        interaction,
        discord.app_commands.Choice(name="work", value="work"),
        "success",
        "{user} made {amount}.",
    )
    msg = interaction.response.send_message.await_args.args[0]
    assert "Administrator" in msg
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
async def test_flavor_add_persists_and_shows_preview() -> None:
    cog = FlavorCog(_make_bot())  # type: ignore[arg-type]
    admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(administrator=True))
    interaction = SimpleNamespace(
        user=admin,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    fake_row = SimpleNamespace(id=uuid.UUID("12345678-1234-5678-1234-567812345678"))

    with (
        patch("shadow_bot.cogs.flavor.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.flavor.narration_db.add_flavor_line", AsyncMock(return_value=fake_row)
        ),
        patch(
            "shadow_bot.cogs.flavor.narration_db.count_flavor_by_section",
            AsyncMock(return_value={("work", "success"): 1}),
        ),
    ):
        await cog.add.callback(
            cog,
            interaction,
            discord.app_commands.Choice(name="work", value="work"),
            "success",
            "{user} walked dogs for {amount}.",
        )

    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "Added line to work.success"
    assert embed.fields[0].name == "Preview"
    assert "Alex walked dogs for 🪙 250 Wisps." in embed.fields[0].value
    assert "12345678" in embed.footer.text


@pytest.mark.asyncio
async def test_flavor_remove_handles_ambiguous_prefix_and_fallback_notice() -> None:
    cog = FlavorCog(_make_bot())  # type: ignore[arg-type]
    admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(administrator=True))
    interaction = SimpleNamespace(
        user=admin,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    row1 = SimpleNamespace(
        id=uuid.UUID("aaaa1111-1234-5678-1234-567812345678"),
        activity_key="work",
        outcome="success",
        text="Line 1",
    )
    row2 = SimpleNamespace(
        id=uuid.UUID("aaaa2222-1234-5678-1234-567812345678"),
        activity_key="work",
        outcome="success",
        text="Line 2",
    )

    with (
        patch("shadow_bot.cogs.flavor.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.flavor.narration_db.find_flavor_line_by_prefix",
            AsyncMock(return_value=[row1, row2]),
        ),
    ):
        await cog.remove.callback(cog, interaction, "aaaa")
    assert "multiple lines" in interaction.response.send_message.await_args.args[0]

    interaction.response.send_message.reset_mock()
    with (
        patch("shadow_bot.cogs.flavor.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.flavor.narration_db.find_flavor_line_by_prefix",
            AsyncMock(return_value=[row1]),
        ),
        patch(
            "shadow_bot.cogs.flavor.narration_db.remove_flavor_line", AsyncMock(return_value=row1)
        ),
        patch(
            "shadow_bot.cogs.flavor.narration_db.count_flavor_by_section",
            AsyncMock(return_value={}),
        ),
    ):
        await cog.remove.callback(cog, interaction, "aaaa1111")
    msg = interaction.response.send_message.await_args.args[0]
    assert "default narration library again" in msg
