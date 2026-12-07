"""Unit tests for European single-zero roulette rules, payouts, and RouletteCog."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shadow_bot.cogs.roulette import RouletteCog
from shadow_bot.domain.amounts import MAX_AMOUNT, CurrencyStyle
from shadow_bot.domain.history import LedgerRow, format_ledger_line
from shadow_bot.domain.roulette import (
    BLACK_NUMBERS,
    RED_NUMBERS,
    BetKind,
    PocketColor,
    RouletteError,
    SpinResult,
    parse_bet,
    pocket_color,
    resolve_spin,
)


def test_wheel_partition_covers_all_37_pockets() -> None:
    assert len(RED_NUMBERS) == 18
    assert len(BLACK_NUMBERS) == 18
    assert RED_NUMBERS.isdisjoint(BLACK_NUMBERS)
    assert RED_NUMBERS | BLACK_NUMBERS | {0} == set(range(37))
    assert pocket_color(0) is PocketColor.GREEN
    assert pocket_color(1) is PocketColor.RED
    assert pocket_color(2) is PocketColor.BLACK

    with pytest.raises(ValueError):
        pocket_color(37)
    with pytest.raises(ValueError):
        pocket_color(-1)


@pytest.mark.parametrize(
    ("raw", "expected_kind", "expected_mult", "sample_win", "sample_lose"),
    [
        ("red", BetKind.COLOR, 1, 1, 2),
        ("BLACK", BetKind.COLOR, 1, 2, 1),
        ("odd", BetKind.PARITY, 1, 17, 18),
        ("even", BetKind.PARITY, 1, 24, 25),
        ("low", BetKind.HALF, 1, 18, 19),
        ("1-18", BetKind.HALF, 1, 1, 36),
        ("high", BetKind.HALF, 1, 19, 18),
        ("19-36", BetKind.HALF, 1, 36, 1),
        ("1st12", BetKind.DOZEN, 2, 12, 13),
        ("2nd12", BetKind.DOZEN, 2, 24, 25),
        ("3rd12", BetKind.DOZEN, 2, 25, 24),
        ("0", BetKind.STRAIGHT, 35, 0, 1),
        ("green", BetKind.STRAIGHT, 35, 0, 2),
        ("17", BetKind.STRAIGHT, 35, 17, 18),
        ("36", BetKind.STRAIGHT, 35, 36, 0),
    ],
)
def test_parse_bet_valid_inputs(
    raw: str, expected_kind: BetKind, expected_mult: int, sample_win: int, sample_lose: int
) -> None:
    bet = parse_bet(raw)
    assert bet.kind is expected_kind
    assert bet.payout_multiplier == expected_mult
    assert sample_win in bet.winning_numbers
    assert sample_lose not in bet.winning_numbers


def test_zero_loses_all_outside_bets() -> None:
    for outside in ("red", "black", "odd", "even", "1-18", "19-36", "1st12", "2nd12", "3rd12"):
        assert 0 not in parse_bet(outside).winning_numbers


def test_parse_bet_rejects_invalid_and_non_canonical_tokens() -> None:
    for bad in ("", "   ", "00", "000", "01", "²", "٠٠", "００", "37", "-1", "purple", "4th12"):
        with pytest.raises(RouletteError):
            parse_bet(bad)
    # Tabs and spaces collapse uniformly.
    assert parse_bet(" 1\t-\t18 ").kind is BetKind.HALF


def test_resolve_spin_win_and_loss_payouts() -> None:
    red = parse_bet("red")
    win = resolve_spin(cash=1_000, wager=250, bet=red, roll=1)
    assert win.won is True
    assert win.net_delta == 250
    assert win.new_cash == 1_250
    assert win.color is PocketColor.RED

    loss = resolve_spin(cash=1_000, wager=250, bet=red, roll=0)
    assert loss.won is False
    assert loss.net_delta == -250
    assert loss.new_cash == 750
    assert loss.color is PocketColor.GREEN

    dozen = parse_bet("2nd12")
    dwin = resolve_spin(cash=500, wager=100, bet=dozen, roll=15)
    assert dwin.won is True
    assert dwin.net_delta == 200
    assert dwin.new_cash == 700

    straight = parse_bet("17")
    swin = resolve_spin(cash=500, wager=100, bet=straight, roll=17)
    assert swin.won is True
    assert swin.net_delta == 3_500
    assert swin.new_cash == 4_000


def test_resolve_spin_guards_wager_debt_and_overflow() -> None:
    red = parse_bet("red")
    with pytest.raises(RouletteError, match="greater than zero"):
        resolve_spin(cash=1_000, wager=0, bet=red, roll=1)
    with pytest.raises(RouletteError, match="spendable cash"):
        resolve_spin(cash=-200, wager=50, bet=red, roll=1)
    with pytest.raises(RouletteError, match="spendable cash"):
        resolve_spin(cash=100, wager=150, bet=red, roll=1)

    straight = parse_bet("0")
    with pytest.raises(RouletteError, match="maximum balance"):
        resolve_spin(cash=MAX_AMOUNT, wager=MAX_AMOUNT // 10, bet=straight, roll=0)
    with pytest.raises(RouletteError, match="overflow"):
        resolve_spin(cash=MAX_AMOUNT - 10, wager=100, bet=red, roll=1)


def test_history_formats_roulette_entries() -> None:
    style = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    win_row = LedgerRow(
        category="roulette_win",
        cash_delta=700,
        bank_delta=0,
        attempted_amount=20,
        applied_amount=700,
        details={"bet": "Number 17", "pocket": 17},
        created_at=now,
    )
    loss_row = LedgerRow(
        category="roulette_loss",
        cash_delta=-250,
        bank_delta=0,
        attempted_amount=250,
        applied_amount=250,
        details={"bet": "Red", "pocket": 0},
        created_at=now,
    )
    assert "**Roulette win** (Number 17 → 17) · +🪙 700 coins" in format_ledger_line(win_row, style)
    assert "**Roulette loss** (Red → 0) · -🪙 250 coins" in format_ledger_line(loss_row, style)


# --- RouletteCog tests -------------------------------------------------------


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

    return SimpleNamespace(database=SimpleNamespace(sessions=_Sessions()))


def _settings():
    return SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )


def test_roulette_cog_registers_command() -> None:
    cog = RouletteCog(_make_bot())  # type: ignore[arg-type]
    names = {c.name for c in cog.get_app_commands()}
    assert names == {"roulette"}


@pytest.mark.asyncio
async def test_roulette_cog_defers_renders_win_and_rejects_bad_bet() -> None:
    bot = _make_bot()
    cog = RouletteCog(bot)  # type: ignore[arg-type]
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50),
        guild_id=100,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    await cog.roulette.callback(cog, ix, amount="100", bet="00")
    assert "single-zero" in ix.response.send_message.await_args.args[0]
    ix.response.defer.assert_not_awaited()

    result = SpinResult(
        bet=parse_bet("red"),
        pocket=7,
        color=PocketColor.RED,
        won=True,
        wager=100,
        net_delta=100,
        new_cash=1_100,
    )
    with (
        patch("shadow_bot.cogs.roulette.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.roulette.roulette_db.spin_roulette",
            AsyncMock(return_value=(MagicMock(), result)),
        ),
    ):
        await cog.roulette.callback(cog, ix, amount="100", bet="red")

    ix.response.defer.assert_awaited_once()
    embed = ix.followup.send.await_args.kwargs["embed"]
    assert "🔴 7 (Red)" in embed.title
    assert "+🪙 100 coins" in embed.description


@pytest.mark.asyncio
async def test_roulette_bet_autocomplete_handles_numbers_and_non_ascii() -> None:
    cog = RouletteCog(_make_bot())  # type: ignore[arg-type]
    ix = SimpleNamespace(guild_id=100)
    choices = await cog._bet_autocomplete(ix, "17")  # type: ignore[arg-type]
    assert choices[0].value == "17"
    assert "35:1" in choices[0].name

    # Non-ASCII superscript and leading-zero inputs never raise.
    assert await cog._bet_autocomplete(ix, "²") == []  # type: ignore[arg-type]
    assert await cog._bet_autocomplete(ix, "01") == []  # type: ignore[arg-type]

    # Empty input does not offer a deceptive generic item that bets on 17.
    empty = await cog._bet_autocomplete(ix, "")  # type: ignore[arg-type]
    assert all(c.value != "17" for c in empty)
