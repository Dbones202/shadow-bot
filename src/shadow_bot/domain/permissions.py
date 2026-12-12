"""Pure delegated capability rules, limit validation, and daily-cap checks.

Per ECONOMY_SPEC.md:
- Role grants can carry an optional per-action maximum and optional maximum per
  local calendar day (in the guild's configured IANA timezone).
- A missing (`None`) limit means unlimited.
- When a member holds multiple roles granting the same capability, the most
  permissive per-action and daily limits apply independently.
- Attempts that exceed a limit are rejected and audited.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shadow_bot.domain.amounts import MAX_AMOUNT, AmountError, parse_amount


class Capability(StrEnum):
    MANAGE_SETTINGS = "manage_settings"
    MANAGE_PERMISSIONS = "manage_permissions"
    MANAGE_ROLE_INCOME = "manage_role_income"
    MANAGE_ACTIVITIES = "manage_activities"
    CREATE_CURRENCY = "create_currency"
    REMOVE_CURRENCY = "remove_currency"
    RESET_ACCOUNTS = "reset_accounts"
    VIEW_AUDIT = "view_audit"
    MANAGE_LOGGING = "manage_logging"
    MANAGE_TICKETS = "manage_tickets"


CAPABILITY_LABELS: dict[Capability, str] = {
    Capability.MANAGE_SETTINGS: "Manage settings",
    Capability.MANAGE_PERMISSIONS: "Manage permissions",
    Capability.MANAGE_ROLE_INCOME: "Manage role income",
    Capability.MANAGE_ACTIVITIES: "Manage activities",
    Capability.CREATE_CURRENCY: "Create currency",
    Capability.REMOVE_CURRENCY: "Remove currency",
    Capability.RESET_ACCOUNTS: "Reset accounts",
    Capability.VIEW_AUDIT: "View audit information",
    Capability.MANAGE_LOGGING: "Manage logging",
    Capability.MANAGE_TICKETS: "Manage tickets",
}

CAPABILITY_DESCRIPTIONS: dict[Capability, str] = {
    Capability.MANAGE_SETTINGS: (
        "Configure `/setup`, `/interest`, `/flavor`, `/gameconfig`, `/store` items, "
        "and `/media channel`."
    ),
    Capability.MANAGE_PERMISSIONS: "Grant, revoke, and inspect role capabilities (`/permissions`).",
    Capability.MANAGE_ROLE_INCOME: "Add, update, remove, and list role income (`/income`).",
    Capability.MANAGE_ACTIVITIES: ("Configure `/activity` rules and start/cancel `/hungrygames`."),
    Capability.CREATE_CURRENCY: "Mint currency via `/economy add` or `/hungrygames` pot seeds.",
    Capability.REMOVE_CURRENCY: "Remove currency via `/economy remove`.",
    Capability.RESET_ACCOUNTS: "Reset member balances to zero via `/economy reset`.",
    Capability.VIEW_AUDIT: "View `/economy audit`, `/audit search`, and other members' `/history`.",
    Capability.MANAGE_LOGGING: "Configure server audit & event logging (`/logging`).",
    Capability.MANAGE_TICKETS: (
        "Configure ticket types, rules, transcripts, and panels (`/tickets`)."
    ),
}

#: Capabilities that consume numeric currency amounts against per-action / daily limits.
LIMITED_CAPABILITIES: frozenset[Capability] = frozenset(
    {Capability.CREATE_CURRENCY, Capability.REMOVE_CURRENCY}
)


class PermissionLimitError(ValueError):
    """Raised when a role permission limit configuration is invalid."""


@dataclass(frozen=True, slots=True)
class CapabilityGrant:
    per_action_limit: int | None
    daily_limit: int | None


@dataclass(frozen=True, slots=True)
class EffectiveGrant:
    allowed: bool
    per_action_limit: int | None = 0
    daily_limit: int | None = 0


UNLIMITED_GRANT = EffectiveGrant(allowed=True, per_action_limit=None, daily_limit=None)
DENIED_GRANT = EffectiveGrant(allowed=False)


@dataclass(frozen=True, slots=True)
class LimitCheckResult:
    allowed: bool
    reason: str | None = None
    remaining_daily: int | None = None


def combine_grants(grants: list[CapabilityGrant]) -> EffectiveGrant:
    """Combine role grants, choosing the most permissive limit in each category."""
    if not grants:
        return DENIED_GRANT

    per_action = (
        None
        if any(g.per_action_limit is None for g in grants)
        else max(g.per_action_limit for g in grants if g.per_action_limit is not None)
    )
    daily = (
        None
        if any(g.daily_limit is None for g in grants)
        else max(g.daily_limit for g in grants if g.daily_limit is not None)
    )
    return EffectiveGrant(allowed=True, per_action_limit=per_action, daily_limit=daily)


def validate_limits(per_action_limit: int | None, daily_limit: int | None) -> None:
    """Validate optional per-action and daily limits before persisting."""
    for label, value in (("Per-action limit", per_action_limit), ("Daily limit", daily_limit)):
        if value is None:
            continue
        if value < 0:
            raise PermissionLimitError(f"{label} cannot be negative.")
        if value > MAX_AMOUNT:
            raise PermissionLimitError(f"{label} is too large.")
    if per_action_limit is not None and daily_limit is not None and per_action_limit > daily_limit:
        raise PermissionLimitError(
            f"Per-action limit ({per_action_limit:,}) cannot exceed daily limit ({daily_limit:,})."
        )


def parse_optional_limit(raw: str | None, *, label: str) -> int | None:
    """Parse an optional limit string (e.g. ``500``, ``2.5k``, ``0``, or ``unlimited``)."""
    if raw is None:
        return None
    text = raw.strip().lower()
    if not text or text in {"none", "unlimited", "inf", "off"}:
        return None
    if text == "0":
        return 0
    try:
        return parse_amount(raw, available=MAX_AMOUNT, what=f"set as {label}")
    except AmountError as exc:
        raise PermissionLimitError(f"Invalid {label}: {exc}") from exc


def format_limit(value: int | None) -> str:
    return "unlimited" if value is None else f"{value:,}"


def check_limit(grant: EffectiveGrant, *, amount: int, used_today: int) -> LimitCheckResult:
    """Check whether ``amount`` fits within ``grant``'s per-action and daily caps."""
    if not grant.allowed:
        return LimitCheckResult(allowed=False, reason="You do not have permission for this action.")
    if amount < 0:
        return LimitCheckResult(allowed=False, reason="Amount cannot be negative.")
    if used_today < 0:
        raise ValueError("used_today cannot be negative")

    if grant.per_action_limit is not None and amount > grant.per_action_limit:
        return LimitCheckResult(
            allowed=False,
            reason=(
                f"Amount ({amount:,}) exceeds your per-action limit ({grant.per_action_limit:,})."
            ),
            remaining_daily=(
                max(0, grant.daily_limit - used_today) if grant.daily_limit is not None else None
            ),
        )

    if grant.daily_limit is not None:
        remaining = max(0, grant.daily_limit - used_today)
        if used_today + amount > grant.daily_limit:
            return LimitCheckResult(
                allowed=False,
                reason=(
                    f"Amount ({amount:,}) exceeds your remaining daily limit "
                    f"({remaining:,} left of {grant.daily_limit:,})."
                ),
                remaining_daily=remaining,
            )
        return LimitCheckResult(allowed=True, remaining_daily=remaining - amount)

    return LimitCheckResult(allowed=True, remaining_daily=None)


def local_calendar_date(now_utc: datetime, timezone_name: str) -> date:
    """Return the local calendar date in ``timezone_name`` for daily limit buckets."""
    moment = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    try:
        tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    return moment.astimezone(tz).date()
