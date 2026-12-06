"""Pure domain logic for automated weekly bank interest.

Matches ECONOMY_SPEC.md:
- Applies automatically only to positive bank balances.
- Whole-integer payouts with half-up rounding (``ROUND_HALF_UP``).
- Scheduled in each guild's configured IANA timezone; persisted in UTC.
- Each weekly period has a single deterministic ``period_start_utc`` used as
  the idempotency key in ``interest_runs`` so restarts never double-pay.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shadow_bot.domain.amounts import MAX_AMOUNT

#: Python ``date.weekday()`` names (0=Monday .. 6=Sunday).
WEEKDAYS: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

#: Maximum weekly rate accepted (100% = 1.0). Fits comfortably in Numeric(12, 10)
#: and prevents hyperinflation typos.
MAX_RATE = Decimal("1")

_TIME_24H = re.compile(r"^(\d{1,2}):(\d{2})$")
_TIME_12H = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", re.IGNORECASE)


class InterestError(ValueError):
    """Raised when an interest configuration value is invalid."""


def parse_interest_rate(raw: str) -> Decimal:
    """Parse a weekly interest rate such as ``2.5%``, ``0.5%``, ``5``, or ``0.025``.

    When a trailing ``%`` is present the number is always divided by 100
    (so ``0.5%`` is ``0.005`` and ``1%`` is ``0.01``). Without ``%``, values
    above ``1`` are treated as percentages (``5`` → ``0.05``) and values in
    ``[0, 1]`` as decimal fractions (``0.025`` → ``0.025``).
    """
    stripped = raw.strip()
    if not stripped:
        raise InterestError("Enter an interest rate, such as `2.5%` or `0.025`.")

    has_percent = stripped.endswith("%")
    number_text = stripped[:-1].strip() if has_percent else stripped
    try:
        value = Decimal(number_text)
    except (InvalidOperation, ValueError) as exc:
        raise InterestError(
            f"`{stripped}` is not a rate I understand. Try `2.5%` or `0.025`."
        ) from exc

    if not value.is_finite():
        raise InterestError(f"`{stripped}` is not a valid rate.")

    if has_percent or value > 1:
        value /= Decimal("100")

    if value < 0 or value > MAX_RATE:
        raise InterestError("Interest rate must be between 0% and 100%.")

    return value.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)


def format_interest_rate(rate: Decimal) -> str:
    """Render a decimal rate as a concise percentage, e.g. ``2.5%`` or ``0.25%``."""
    percent = (rate * Decimal("100")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    text = f"{percent.normalize():f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def parse_local_time(raw: str) -> time:
    """Parse a local wall-clock time in 24h (``18:30``) or 12h (``6:30pm``, ``9am``) form."""
    text = raw.strip()
    if not text:
        raise InterestError("Enter a time such as `00:00`, `18:30`, or `9am`.")

    match_24 = _TIME_24H.match(text)
    if match_24:
        hour, minute = int(match_24.group(1)), int(match_24.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise InterestError(f"`{text}` is not a valid 24-hour time (use `00:00`–`23:59`).")
        return time(hour, minute)

    match_12 = _TIME_12H.match(text)
    if match_12:
        hour = int(match_12.group(1))
        minute = int(match_12.group(2) or 0)
        meridiem = match_12.group(3).lower()
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            raise InterestError(f"`{text}` is not a valid 12-hour time (e.g. `9am`, `6:30pm`).")
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
        return time(hour, minute)

    raise InterestError(
        f"`{text}` is not a time I understand. Try `00:00`, `18:30`, `9am`, or `6:30pm`."
    )


def format_local_time(value: time) -> str:
    """Render a ``time`` as ``HH:MM``."""
    return value.strftime("%H:%M")


def weekday_name(weekday: int) -> str:
    """Return the English weekday name for ``0..6`` (Monday..Sunday)."""
    if not 0 <= weekday <= 6:
        raise InterestError(f"Weekday must be between 0 (Monday) and 6 (Sunday), not {weekday}.")
    return WEEKDAYS[weekday]


def calculate_interest(bank: int, rate: Decimal) -> int:
    """Compute whole-integer interest for one account, half-up.

    Returns ``0`` for zero or negative bank balances, or zero rate. Caps the
    payout so ``bank + payout`` can never overflow PostgreSQL ``BIGINT``.
    """
    if bank <= 0 or rate <= 0:
        return 0
    raw = (Decimal(bank) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    payout = int(raw)
    headroom = MAX_AMOUNT - bank
    if headroom <= 0:
        return 0
    return min(payout, headroom)


def _zone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise InterestError(f"Unknown timezone `{timezone_name}`.") from exc


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def most_recent_period_start_utc(
    now_utc: datetime,
    *,
    weekday: int,
    local_time: time,
    timezone_name: str,
) -> datetime:
    """Return the UTC instant of the most recent scheduled payout ``<= now_utc``.

    Uses ``fold=0`` so a fall-back DST overlap always resolves deterministically
    to the first occurrence rather than firing twice.
    """
    if not 0 <= weekday <= 6:
        raise InterestError(f"Invalid weekday {weekday}.")
    tz = _zone(timezone_name)
    now = _as_utc(now_utc)
    now_local = now.astimezone(tz)

    local_t = local_time.replace(fold=0)
    days_back = (now_local.weekday() - weekday) % 7
    candidate_date = now_local.date() - timedelta(days=days_back)
    candidate = datetime.combine(candidate_date, local_t, tzinfo=tz).astimezone(UTC)
    if candidate > now:
        candidate_date -= timedelta(days=7)
        candidate = datetime.combine(candidate_date, local_t, tzinfo=tz).astimezone(UTC)
    return candidate


def next_period_start_utc(
    now_utc: datetime,
    *,
    weekday: int,
    local_time: time,
    timezone_name: str,
) -> datetime:
    """Return the UTC instant of the next scheduled payout strictly ``> now_utc``."""
    if not 0 <= weekday <= 6:
        raise InterestError(f"Invalid weekday {weekday}.")
    tz = _zone(timezone_name)
    now = _as_utc(now_utc)
    now_local = now.astimezone(tz)

    local_t = local_time.replace(fold=0)
    days_ahead = (weekday - now_local.weekday()) % 7
    candidate_date = now_local.date() + timedelta(days=days_ahead)
    candidate = datetime.combine(candidate_date, local_t, tzinfo=tz).astimezone(UTC)
    if candidate <= now:
        candidate_date += timedelta(days=7)
        candidate = datetime.combine(candidate_date, local_t, tzinfo=tz).astimezone(UTC)
    return candidate


def is_period_due(
    *,
    period_start_utc: datetime,
    policy_updated_at: datetime,
    enabled: bool,
    rate: Decimal,
) -> bool:
    """Whether ``period_start_utc`` is eligible to run automatically.

    Requiring ``period_start_utc >= policy_updated_at`` prevents enabling or
    editing a policy mid-week from retroactively paying out a prior week's
    period, while still catching up if the bot was offline across the scheduled
    payout time.
    """
    if not enabled or rate <= 0:
        return False
    return _as_utc(period_start_utc) >= _as_utc(policy_updated_at)
