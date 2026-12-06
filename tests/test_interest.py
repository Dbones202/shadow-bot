from __future__ import annotations

from datetime import UTC, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

from shadow_bot.cogs.interest import InterestCog
from shadow_bot.domain.amounts import MAX_AMOUNT, CurrencyStyle
from shadow_bot.domain.history import AuditRow, format_audit_line
from shadow_bot.domain.interest import (
    InterestError,
    calculate_interest,
    format_interest_rate,
    format_local_time,
    is_period_due,
    most_recent_period_start_utc,
    next_period_start_utc,
    parse_interest_rate,
    parse_local_time,
    weekday_name,
)

STYLE = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")


# --- Rate & time parsing -----------------------------------------------------


def test_parse_interest_rate_handles_percent_and_decimal_forms() -> None:
    assert parse_interest_rate("2.5%") == Decimal("0.0250000000")
    assert parse_interest_rate("0.5%") == Decimal("0.0050000000")
    assert parse_interest_rate("1%") == Decimal("0.0100000000")
    assert parse_interest_rate("5") == Decimal("0.0500000000")
    assert parse_interest_rate("0.025") == Decimal("0.0250000000")
    assert parse_interest_rate("0%") == Decimal("0.0000000000")
    assert parse_interest_rate("100%") == Decimal("1.0000000000")


@pytest.mark.parametrize("bad", ["", "-1%", "101%", "150", "abc", "NaN", "Infinity"])
def test_parse_interest_rate_rejects_invalid(bad: str) -> None:
    with pytest.raises(InterestError):
        parse_interest_rate(bad)


def test_format_interest_rate_strips_trailing_zeros() -> None:
    assert format_interest_rate(Decimal("0.025")) == "2.5%"
    assert format_interest_rate(Decimal("0.05")) == "5%"
    assert format_interest_rate(Decimal("0.0025")) == "0.25%"
    assert format_interest_rate(Decimal("0")) == "0%"


def test_parse_local_time_accepts_24h_and_12h() -> None:
    assert parse_local_time("00:00") == time(0, 0)
    assert parse_local_time("9:30") == time(9, 30)
    assert parse_local_time("23:59") == time(23, 59)
    assert parse_local_time("12am") == time(0, 0)
    assert parse_local_time("12:30am") == time(0, 30)
    assert parse_local_time("12pm") == time(12, 0)
    assert parse_local_time("6:30 PM") == time(18, 30)
    assert parse_local_time("9am") == time(9, 0)
    assert format_local_time(time(6, 5)) == "06:05"


@pytest.mark.parametrize("bad", ["", "24:00", "12:60", "0am", "13pm", "noon"])
def test_parse_local_time_rejects_invalid(bad: str) -> None:
    with pytest.raises(InterestError):
        parse_local_time(bad)


def test_weekday_name_maps_python_weekday_indices() -> None:
    assert weekday_name(0) == "Monday"
    assert weekday_name(6) == "Sunday"
    with pytest.raises(InterestError):
        weekday_name(7)


# --- Payout math -------------------------------------------------------------


def test_calculate_interest_uses_half_up_and_only_positive_balances() -> None:
    # 10 * 5% = 0.5 -> rounds half-up to 1 (banker's rounding would give 0).
    assert calculate_interest(10, Decimal("0.05")) == 1
    # 35 * 10% = 3.5 -> 4; 33 * 10% = 3.3 -> 3.
    assert calculate_interest(35, Decimal("0.10")) == 4
    assert calculate_interest(33, Decimal("0.10")) == 3
    # Zero and negative balances never earn interest.
    assert calculate_interest(0, Decimal("0.05")) == 0
    assert calculate_interest(-5_000, Decimal("0.05")) == 0
    assert calculate_interest(1_000, Decimal("0")) == 0


def test_calculate_interest_caps_before_bigint_overflow() -> None:
    assert calculate_interest(MAX_AMOUNT - 5, Decimal("0.5")) == 5
    assert calculate_interest(MAX_AMOUNT, Decimal("0.5")) == 0


# --- Scheduling & DST --------------------------------------------------------


def test_period_boundaries_in_utc_before_at_and_after_schedule() -> None:
    # Sunday = 6. 2026-12-06 is a Sunday.
    before = datetime(2026, 12, 6, 11, 59, tzinfo=UTC)
    assert most_recent_period_start_utc(
        before, weekday=6, local_time=time(12, 0), timezone_name="UTC"
    ) == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    assert next_period_start_utc(
        before, weekday=6, local_time=time(12, 0), timezone_name="UTC"
    ) == datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

    exact = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert most_recent_period_start_utc(
        exact, weekday=6, local_time=time(12, 0), timezone_name="UTC"
    ) == datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert next_period_start_utc(
        exact, weekday=6, local_time=time(12, 0), timezone_name="UTC"
    ) == datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def test_period_boundaries_respect_guild_timezone_and_dst() -> None:
    # America/Denver in winter is UTC-7: Sunday 00:00 local == Sunday 07:00 UTC.
    now_winter = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
    assert most_recent_period_start_utc(
        now_winter, weekday=6, local_time=time(0, 0), timezone_name="America/Denver"
    ) == datetime(2026, 12, 6, 7, 0, tzinfo=UTC)

    # America/Denver in summer (MDT, UTC-6): Sunday 00:00 local == Sunday 06:00 UTC.
    now_summer = datetime(2026, 7, 5, 7, 0, tzinfo=UTC)
    assert most_recent_period_start_utc(
        now_summer, weekday=6, local_time=time(0, 0), timezone_name="America/Denver"
    ) == datetime(2026, 7, 5, 6, 0, tzinfo=UTC)


def test_is_period_due_prevents_retroactive_payout_but_allows_downtime_catchup() -> None:
    last_sunday = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)
    wednesday_setup = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    next_sunday = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)

    # Configured on Wednesday: last Sunday must NOT fire retroactively.
    assert (
        is_period_due(
            period_start_utc=last_sunday,
            policy_updated_at=wednesday_setup,
            enabled=True,
            rate=Decimal("0.05"),
        )
        is False
    )
    # Next Sunday arrives (even if bot was down and wakes up late): MUST fire.
    assert (
        is_period_due(
            period_start_utc=next_sunday,
            policy_updated_at=wednesday_setup,
            enabled=True,
            rate=Decimal("0.05"),
        )
        is True
    )
    # Disabled or zero rate never fires.
    assert (
        is_period_due(
            period_start_utc=next_sunday,
            policy_updated_at=wednesday_setup,
            enabled=False,
            rate=Decimal("0.05"),
        )
        is False
    )
    assert (
        is_period_due(
            period_start_utc=next_sunday,
            policy_updated_at=wednesday_setup,
            enabled=True,
            rate=Decimal("0"),
        )
        is False
    )


def test_format_audit_line_renders_interest_paid() -> None:
    moment = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    line = format_audit_line(
        AuditRow(
            event_type="interest_paid",
            succeeded=True,
            details={"accounts_paid": 12, "total_paid": 3_450},
            created_at=moment,
        ),
        STYLE,
    )
    assert "**Bank interest paid** · 12 account(s) · +🪙 3,450 coins" in line


# --- Cog wiring & scheduler --------------------------------------------------


def _make_bot():
    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace()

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
    )


def test_interest_cog_registers_admin_group_and_subcommands() -> None:
    cog = InterestCog(_make_bot())  # type: ignore[arg-type]
    (group,) = cog.get_app_commands()
    assert group.name == "interest"
    assert group.default_permissions == discord.Permissions(administrator=True)
    assert {cmd.name for cmd in group.commands} == {"set", "enable", "disable", "show"}


@pytest.mark.asyncio
async def test_interest_set_rejects_non_admin_and_saves_for_admin() -> None:
    cog = InterestCog(_make_bot())  # type: ignore[arg-type]
    non_admin = SimpleNamespace(id=10, guild_permissions=SimpleNamespace(administrator=False))
    interaction = SimpleNamespace(
        user=non_admin,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    await cog.set_policy.callback(
        cog,
        interaction,
        "2.5%",
        discord.app_commands.Choice(name="Sunday", value=6),
        "00:00",
        True,
    )
    assert "Administrator" in interaction.response.send_message.await_args.args[0]

    admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(administrator=True))
    admin_ix = SimpleNamespace(
        user=admin,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    settings = SimpleNamespace(
        timezone="America/Denver",
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )

    with (
        patch("shadow_bot.cogs.interest.economy.get_settings", AsyncMock(return_value=settings)),
        patch("shadow_bot.cogs.interest.interest_db.upsert_policy", AsyncMock()),
        patch(
            "shadow_bot.cogs.interest.interest_db.preview_interest",
            AsyncMock(return_value=(4, 1_200)),
        ),
    ):
        await cog.set_policy.callback(
            cog,
            admin_ix,
            "2.5%",
            discord.app_commands.Choice(name="Sunday", value=6),
            "9am",
            True,
        )

    embed = admin_ix.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "Bank interest configured"
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Rate"] == "2.5%"
    assert "Sunday at 09:00 (America/Denver)" in fields["Schedule"]
    assert "4 account(s)" in fields["Current-balance estimate"]


@pytest.mark.asyncio
async def test_process_due_guilds_skips_retroactive_and_pays_due_period() -> None:
    cog = InterestCog(_make_bot())  # type: ignore[arg-type]
    now = datetime(2026, 12, 6, 8, 5, tzinfo=UTC)  # Sunday 01:05 America/Denver
    due_policy = SimpleNamespace(
        guild_id=1,
        enabled=True,
        rate=Decimal("0.05"),
        weekday=6,
        local_time=time(0, 0),
        updated_at=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )
    fresh_policy = SimpleNamespace(
        guild_id=2,
        enabled=True,
        rate=Decimal("0.05"),
        weekday=6,
        local_time=time(0, 0),
        updated_at=datetime(2026, 12, 6, 7, 30, tzinfo=UTC),  # updated AFTER 07:00 UTC period
    )
    guild_settings = SimpleNamespace(timezone="America/Denver", economy_enabled=True)
    fake_run = SimpleNamespace(accounts_paid=3, total_paid=150)

    exec_mock = AsyncMock(return_value=fake_run)
    with (
        patch(
            "shadow_bot.cogs.interest.interest_db.list_enabled_policies",
            AsyncMock(return_value=[(due_policy, guild_settings), (fresh_policy, guild_settings)]),
        ),
        patch("shadow_bot.cogs.interest.interest_db.execute_interest_run", exec_mock),
    ):
        paid = await cog.process_due_guilds(now)

    assert paid == 1
    assert exec_mock.await_count == 1
    assert exec_mock.await_args.args[1] == 1
