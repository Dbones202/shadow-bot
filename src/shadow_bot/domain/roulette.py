"""Pure European single-zero roulette rules — wheel layout, bets, and payout math.

Zero Discord or database dependencies so every pocket color, bet alias,
payout multiplier, overflow guard, and zero-pocket edge case can be tested
deterministically with an injected roll.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from shadow_bot.domain.amounts import MAX_AMOUNT
from shadow_bot.domain.banking import spendable

WHEEL_SIZE = 37  # European single-zero wheel: 0..36

RED_NUMBERS: frozenset[int] = frozenset(
    {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
)
BLACK_NUMBERS: frozenset[int] = frozenset(range(1, 37)) - RED_NUMBERS


class RouletteError(ValueError):
    """Raised when a roulette bet or wager violates a rule. Safe to show a member."""


class PocketColor(StrEnum):
    GREEN = "green"
    RED = "red"
    BLACK = "black"


COLOR_EMOJI: dict[PocketColor, str] = {
    PocketColor.GREEN: "🟢",
    PocketColor.RED: "🔴",
    PocketColor.BLACK: "⚫",
}


class BetKind(StrEnum):
    COLOR = "color"
    PARITY = "parity"
    HALF = "half"
    DOZEN = "dozen"
    STRAIGHT = "straight"


@dataclass(frozen=True, slots=True)
class RouletteBet:
    """A validated roulette bet with its net profit multiplier and winning pockets."""

    kind: BetKind
    label: str
    payout_multiplier: int  # Net profit multiplier (1 = 1:1, 2 = 2:1, 35 = 35:1)
    winning_numbers: frozenset[int]


@dataclass(frozen=True, slots=True)
class SpinResult:
    """Outcome of a single roulette spin."""

    bet: RouletteBet
    pocket: int
    color: PocketColor
    won: bool
    wager: int
    net_delta: int
    new_cash: int


def pocket_color(pocket: int) -> PocketColor:
    if not 0 <= pocket <= 36:
        raise ValueError(f"Roulette pocket must be 0..36, got {pocket}")
    if pocket == 0:
        return PocketColor.GREEN
    return PocketColor.RED if pocket in RED_NUMBERS else PocketColor.BLACK


_NAMED_BETS: dict[str, RouletteBet] = {
    "red": RouletteBet(BetKind.COLOR, "Red", 1, RED_NUMBERS),
    "black": RouletteBet(BetKind.COLOR, "Black", 1, BLACK_NUMBERS),
    "green": RouletteBet(BetKind.STRAIGHT, "0 (Green)", 35, frozenset({0})),
    "odd": RouletteBet(BetKind.PARITY, "Odd", 1, frozenset(n for n in range(1, 37) if n % 2 == 1)),
    "even": RouletteBet(
        BetKind.PARITY, "Even", 1, frozenset(n for n in range(1, 37) if n % 2 == 0)
    ),
    "low": RouletteBet(BetKind.HALF, "Low (1–18)", 1, frozenset(range(1, 19))),
    "1-18": RouletteBet(BetKind.HALF, "Low (1–18)", 1, frozenset(range(1, 19))),
    "high": RouletteBet(BetKind.HALF, "High (19–36)", 1, frozenset(range(19, 37))),
    "19-36": RouletteBet(BetKind.HALF, "High (19–36)", 1, frozenset(range(19, 37))),
    "1st12": RouletteBet(BetKind.DOZEN, "1st 12 (1–12)", 2, frozenset(range(1, 13))),
    "1-12": RouletteBet(BetKind.DOZEN, "1st 12 (1–12)", 2, frozenset(range(1, 13))),
    "first": RouletteBet(BetKind.DOZEN, "1st 12 (1–12)", 2, frozenset(range(1, 13))),
    "2nd12": RouletteBet(BetKind.DOZEN, "2nd 12 (13–24)", 2, frozenset(range(13, 25))),
    "13-24": RouletteBet(BetKind.DOZEN, "2nd 12 (13–24)", 2, frozenset(range(13, 25))),
    "second": RouletteBet(BetKind.DOZEN, "2nd 12 (13–24)", 2, frozenset(range(13, 25))),
    "3rd12": RouletteBet(BetKind.DOZEN, "3rd 12 (25–36)", 2, frozenset(range(25, 37))),
    "25-36": RouletteBet(BetKind.DOZEN, "3rd 12 (25–36)", 2, frozenset(range(25, 37))),
    "third": RouletteBet(BetKind.DOZEN, "3rd 12 (25–36)", 2, frozenset(range(25, 37))),
}

#: Human-friendly autocomplete catalog `(display_name, value)`.
BET_SUGGESTIONS: tuple[tuple[str, str], ...] = (
    ("Red (1:1)", "red"),
    ("Black (1:1)", "black"),
    ("Odd (1:1)", "odd"),
    ("Even (1:1)", "even"),
    ("Low 1–18 (1:1)", "1-18"),
    ("High 19–36 (1:1)", "19-36"),
    ("1st 12: 1–12 (2:1)", "1st12"),
    ("2nd 12: 13–24 (2:1)", "2nd12"),
    ("3rd 12: 25–36 (2:1)", "3rd12"),
    ("0 / Green (35:1)", "0"),
)


_ASCII_DIGITS_RE = re.compile(r"[0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_bet_token(raw: str) -> str:
    """Collapse all whitespace and lowercase a bet input consistently."""
    return _WHITESPACE_RE.sub("", raw).lower()


def parse_straight_number(token: str) -> int | None:
    """Return ``0..36`` if ``token`` is a canonical ASCII integer in range, else ``None``.

    Rejects leading-zero forms like ``00``, ``000``, or ``01`` and non-ASCII
    digits such as ``²`` or fullwidth numerals.
    """
    if not _ASCII_DIGITS_RE.fullmatch(token):
        return None
    if len(token) > 1 and token.startswith("0"):
        return None
    num = int(token)
    return num if 0 <= num <= 36 else None


def parse_bet(raw: str) -> RouletteBet:
    """Parse a member's roulette bet string into a validated ``RouletteBet``."""
    token = normalize_bet_token(raw)
    if not token:
        raise RouletteError(
            "Choose a bet: `red`, `black`, `odd`, `even`, `1-18`, `19-36`, "
            "`1st12`, `2nd12`, `3rd12`, or a number from `0` to `36`."
        )
    if token in _NAMED_BETS:
        return _NAMED_BETS[token]
    if _ASCII_DIGITS_RE.fullmatch(token):
        if token == "00":
            raise RouletteError(
                "This wheel is European single-zero (`0`–`36`), with no `00` pocket."
            )
        num = parse_straight_number(token)
        if num is not None:
            label = "0 (Green)" if num == 0 else f"Number {num}"
            return RouletteBet(BetKind.STRAIGHT, label, 35, frozenset({num}))
        raise RouletteError("Straight number bets must be a whole number from `0` to `36`.")
    raise RouletteError(
        f"Unknown bet `{raw.strip()}`. Try `red`, `black`, `odd`, `even`, `1-18`, `19-36`, "
        "`1st12`, `2nd12`, `3rd12`, or a number `0`–`36`."
    )


def resolve_spin(*, cash: int, wager: int, bet: RouletteBet, roll: int) -> SpinResult:
    """Resolve one roulette spin against ``cash`` with an injected pocket ``roll``."""
    if wager <= 0:
        raise RouletteError("Wager must be greater than zero.")
    available = spendable(cash)
    if wager > available:
        raise RouletteError(f"You only have {available:,} in spendable cash to wager.")
    if wager > MAX_AMOUNT // bet.payout_multiplier:
        raise RouletteError("That wager's potential payout exceeds the maximum balance limit.")

    potential_profit = wager * bet.payout_multiplier
    if cash + potential_profit > MAX_AMOUNT:
        raise RouletteError("That wager's potential payout would overflow your cash balance.")

    color = pocket_color(roll)
    won = roll in bet.winning_numbers
    net_delta = potential_profit if won else -wager
    return SpinResult(
        bet=bet,
        pocket=roll,
        color=color,
        won=won,
        wager=wager,
        net_delta=net_delta,
        new_cash=cash + net_delta,
    )
