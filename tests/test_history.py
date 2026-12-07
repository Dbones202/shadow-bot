from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shadow_bot.cogs.admin import AdminEconomyCog
from shadow_bot.cogs.economy import EconomyCog
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.history import (
    AuditRow,
    LedgerRow,
    categories_for_filter,
    compute_page,
    format_audit_line,
    format_ledger_line,
    format_signed_money,
)

STYLE = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")
NOW = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
TS = f"<t:{int(NOW.timestamp())}:R>"


def _ledger(category: str, **overrides: object) -> LedgerRow:
    defaults: dict[str, object] = {
        "category": category,
        "cash_delta": 0,
        "bank_delta": 0,
        "attempted_amount": None,
        "applied_amount": None,
        "details": {},
        "created_at": NOW,
        "counterparty_user_id": None,
        "actor_user_id": None,
    }
    defaults.update(overrides)
    return LedgerRow(**defaults)  # type: ignore[arg-type]


def _audit(event_type: str, **overrides: object) -> AuditRow:
    defaults: dict[str, object] = {
        "event_type": event_type,
        "succeeded": True,
        "details": {},
        "created_at": NOW,
        "actor_user_id": None,
        "subject_user_id": None,
    }
    defaults.update(overrides)
    return AuditRow(**defaults)  # type: ignore[arg-type]


# --- Pagination & filters ----------------------------------------------------


def test_compute_page_handles_empty_and_single_page() -> None:
    empty = compute_page(1, 0, page_size=10)
    assert (empty.page, empty.total_pages, empty.offset, empty.has_prev, empty.has_next) == (
        1,
        1,
        0,
        False,
        False,
    )
    single = compute_page(1, 10, page_size=10)
    assert (single.page, single.total_pages, single.has_prev, single.has_next) == (
        1,
        1,
        False,
        False,
    )


def test_compute_page_clamps_out_of_range_pages() -> None:
    low = compute_page(0, 25, page_size=10)
    assert (low.page, low.total_pages, low.offset, low.has_prev, low.has_next) == (
        1,
        3,
        0,
        False,
        True,
    )
    mid = compute_page(2, 25, page_size=10)
    assert (mid.page, mid.offset, mid.has_prev, mid.has_next) == (2, 10, True, True)
    high = compute_page(99, 25, page_size=10)
    assert (high.page, high.offset, high.has_prev, high.has_next) == (3, 20, True, False)


def test_compute_page_rejects_nonpositive_page_size() -> None:
    with pytest.raises(ValueError):
        compute_page(1, 5, page_size=0)


def test_categories_for_filter_resolves_known_and_rejects_unknown() -> None:
    assert categories_for_filter(None) is None
    assert categories_for_filter("all") is None
    assert "deposit" in (categories_for_filter("banking") or ())
    assert "store_purchase" in (categories_for_filter("store") or ())
    with pytest.raises(ValueError):
        categories_for_filter("unknown_group")


def test_format_signed_money_handles_positive_negative_and_zero() -> None:
    assert format_signed_money(1, STYLE) == "+🪙 1 coin"
    assert format_signed_money(250, STYLE) == "+🪙 250 coins"
    assert format_signed_money(-1, STYLE) == "-🪙 1 coin"
    assert format_signed_money(-500, STYLE) == "-🪙 500 coins"
    assert format_signed_money(0, STYLE) == "🪙 0 coins"


# --- Ledger formatting -------------------------------------------------------


def test_format_ledger_line_banking_categories() -> None:
    dep = format_ledger_line(
        _ledger("deposit", cash_delta=-500, bank_delta=500, applied_amount=500), STYLE
    )
    assert dep == f"{TS} — **Deposit** · moved 🪙 500 coins to bank"

    wd = format_ledger_line(
        _ledger("withdraw", cash_delta=200, bank_delta=-200, applied_amount=200), STYLE
    )
    assert wd == f"{TS} — **Withdraw** · moved 🪙 200 coins to cash"

    sent = format_ledger_line(_ledger("pay_sent", cash_delta=-100, counterparty_user_id=222), STYLE)
    assert sent == f"{TS} — **Paid** <@222> · -🪙 100 coins"

    recv_departed = format_ledger_line(
        _ledger("pay_received", cash_delta=100, counterparty_user_id=None), STYLE
    )
    assert recv_departed == f"{TS} — **Received** from departed member · +🪙 100 coins"


def test_format_ledger_line_activities_and_split_fine() -> None:
    work = format_ledger_line(_ledger("work_success", cash_delta=300), STYLE)
    assert work == f"{TS} — **Work** · +🪙 300 coins"

    steal_ok = format_ledger_line(
        _ledger("steal_success", cash_delta=150, counterparty_user_id=333), STYLE
    )
    assert steal_ok == f"{TS} — **Stole** from <@333> · +🪙 150 coins"

    steal_loss = format_ledger_line(
        _ledger("steal_loss", cash_delta=-150, counterparty_user_id=444), STYLE
    )
    assert steal_loss == f"{TS} — **Stolen** by <@444> · -🪙 150 coins"

    fine = format_ledger_line(
        _ledger(
            "crime_fine",
            cash_delta=-60,
            bank_delta=-40,
            details={"attempted": 150, "collected": 100, "uncollected": 50},
        ),
        STYLE,
    )
    assert fine == (
        f"{TS} — **Crime fine** · -🪙 100 coins (cash -60, bank -40) (🪙 50 coins uncollected)"
    )


def test_format_ledger_line_income_games_store_admin_and_fallback() -> None:
    role = format_ledger_line(
        _ledger("role_income", cash_delta=400, details={"role_id": "999"}), STYLE
    )
    assert role == f"{TS} — **Role income** (<@&999>) · +🪙 400 coins"

    grant = format_ledger_line(_ledger("admin_grant", bank_delta=1000), STYLE)
    assert grant == f"{TS} — **Admin grant** (bank) · +🪙 1,000 coins"

    remove = format_ledger_line(_ledger("admin_remove", cash_delta=-250), STYLE)
    assert remove == f"{TS} — **Admin removal** (cash) · -🪙 250 coins"

    entry = format_ledger_line(_ledger("game_entry", cash_delta=-250), STYLE)
    assert entry == f"{TS} — **Game entry** · -🪙 250 coins"

    refund = format_ledger_line(_ledger("game_refund", cash_delta=250), STYLE)
    assert refund == f"{TS} — **Game refund** · +🪙 250 coins"

    prize = format_ledger_line(
        _ledger("game_prize", cash_delta=1500, details={"place": "1"}), STYLE
    )
    assert prize == f"{TS} — **Game prize** (#1) · +🪙 1,500 coins"

    store_one = format_ledger_line(
        _ledger(
            "store_purchase",
            cash_delta=-500,
            details={"item_name": "VIP Flex", "quantity": 1},
        ),
        STYLE,
    )
    assert store_one == f"{TS} — **Store** · VIP Flex · -🪙 500 coins"

    store_many = format_ledger_line(
        _ledger(
            "store_purchase",
            cash_delta=-1000,
            details={"item_name": "VIP Flex", "quantity": 2},
        ),
        STYLE,
    )
    assert store_many == f"{TS} — **Store** · 2× VIP Flex · -🪙 1,000 coins"

    interest = format_ledger_line(_ledger("interest", bank_delta=50), STYLE)
    assert interest == f"{TS} — **Bank interest** · +🪙 50 coins"

    future = format_ledger_line(_ledger("blackjack_win", cash_delta=75), STYLE)
    assert future == f"{TS} — **Blackjack Win** · +🪙 75 coins"


# --- Audit formatting --------------------------------------------------------


def test_format_audit_line_covers_all_known_and_unknown_events() -> None:
    created = format_audit_line(
        _audit(
            "currency_created",
            actor_user_id=None,
            subject_user_id=222,
            details={
                "amount": 500,
                "destination": "bank",
                "actor_user_id": "111",
                "authority": "app_owner",
            },
        ),
        STYLE,
    )
    assert created == (
        f"{TS} — **Currency created** · <@111> → <@222> · +🪙 500 coins (bank, app_owner)"
    )

    seed = format_audit_line(
        _audit(
            "currency_created",
            actor_user_id=111,
            subject_user_id=None,
            details={"amount": 5000, "reason": "hungrygames_seed", "authority": "guild_owner"},
        ),
        STYLE,
    )
    assert seed == f"{TS} — **Game seed** · <@111> seeded 🪙 5,000 coins (guild_owner)"

    removed = format_audit_line(
        _audit(
            "currency_removed",
            actor_user_id=111,
            subject_user_id=None,
            details={
                "removed": 300,
                "uncollected": 200,
                "source": "cash",
                "authority": "guild_admin",
            },
        ),
        STYLE,
    )
    assert removed == (
        f"{TS} — **Currency removed** · <@111> → departed member · "
        "-🪙 300 coins (cash, guild_admin) (🪙 200 coins uncollected)"
    )

    complete = format_audit_line(
        _audit("game_complete", details={"game_number": 7, "pot": 2500}), STYLE
    )
    assert complete == f"{TS} — **Game #7 complete** · pot 🪙 2,500 coins"

    cancelled = format_audit_line(
        _audit("game_cancelled", details={"reason": "too_few_players", "refunded": 2}), STYLE
    )
    assert cancelled == f"{TS} — **Game cancelled** (too_few_players, 2 refunded)"

    admin_reset = format_ledger_line(
        _ledger("admin_reset", cash_delta=-500, bank_delta=-1_200),
        STYLE,
    )
    assert admin_reset == f"{TS} — **Account reset** · cash -500, bank -1,200"

    account_reset = format_audit_line(
        _audit(
            "account_reset",
            actor_user_id=111,
            subject_user_id=222,
            details={"previous_cash": 500, "previous_bank": 1200, "authority": "delegated"},
        ),
        STYLE,
    )
    assert account_reset == (
        f"{TS} — **Account reset** · <@111> → <@222> · was cash 500, bank 1,200, delegated"
    )

    granted = format_audit_line(
        _audit(
            "permission_granted",
            actor_user_id=111,
            details={"role_id": "555", "capability": "create_currency"},
        ),
        STYLE,
    )
    assert granted == f"{TS} — **Permission granted** · <@111> → <@&555> · `create_currency`"

    revoked = format_audit_line(
        _audit(
            "permission_revoked",
            actor_user_id=111,
            details={"role_id": "555", "capability": "create_currency"},
        ),
        STYLE,
    )
    assert revoked == f"{TS} — **Permission revoked** · <@111> → <@&555> · `create_currency`"

    denied_create = format_audit_line(
        _audit(
            "currency_created",
            succeeded=False,
            actor_user_id=111,
            details={"amount": 5000, "reason": "exceeds daily limit"},
        ),
        STYLE,
    )
    assert (
        denied_create
        == f"{TS} — **Currency create denied** · <@111> · 🪙 5,000 coins (exceeds daily limit)"
    )

    denied_remove = format_audit_line(
        _audit(
            "currency_removed",
            succeeded=False,
            actor_user_id=111,
            details={"amount": 2000, "reason": "exceeds per-action limit"},
        ),
        STYLE,
    )
    assert (
        denied_remove
        == f"{TS} — **Currency remove denied** · <@111> · 🪙 2,000 coins (exceeds per-action limit)"
    )

    other = format_audit_line(
        _audit("custom_event", succeeded=False, actor_user_id=111, subject_user_id=222),
        STYLE,
    )
    assert other == f"{TS} — **Custom Event** (denied) · <@111> → <@222>"


# --- Cog wiring & access control --------------------------------------------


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
    )


def test_history_and_audit_commands_are_registered() -> None:
    econ_cog = EconomyCog(_make_bot())  # type: ignore[arg-type]
    econ_names = {cmd.name for cmd in econ_cog.get_app_commands()}
    assert "history" in econ_names

    admin_cog = AdminEconomyCog(_make_bot())  # type: ignore[arg-type]
    (group,) = admin_cog.get_app_commands()
    assert group.name == "economy"
    assert {"add", "remove", "reset", "audit"} <= {cmd.name for cmd in group.commands}


@pytest.mark.asyncio
async def test_non_admin_cannot_view_another_members_history() -> None:
    bot = _make_bot()
    cog = EconomyCog(bot)  # type: ignore[arg-type]
    settings = SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )
    caller = SimpleNamespace(
        id=10,
        display_name="Alice",
        bot=False,
        roles=[],
    )
    other = SimpleNamespace(id=20, display_name="Bob", bot=False)
    interaction = SimpleNamespace(
        user=caller,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with patch("shadow_bot.cogs.economy.economy.get_settings", AsyncMock(return_value=settings)):
        await cog.history.callback(cog, interaction, member=other)

    msg = interaction.response.send_message.await_args.args[0]
    assert "own transaction history" in msg
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
async def test_admin_can_view_another_members_history_and_gets_embed() -> None:
    bot = _make_bot()
    cog = EconomyCog(bot)  # type: ignore[arg-type]
    settings = SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )
    admin_user = SimpleNamespace(
        id=1,
        display_name="Owner",
        bot=False,
        roles=[],
    )
    other = SimpleNamespace(id=20, display_name="Bob", bot=False)
    interaction = SimpleNamespace(
        user=admin_user,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    sample = [_ledger("work_success", cash_delta=200)]

    with (
        patch("shadow_bot.cogs.economy.economy.get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.cogs.economy.history_db.list_member_history",
            AsyncMock(return_value=(sample, 1)),
        ),
    ):
        await cog.history.callback(cog, interaction, member=other)

    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "Bob's transaction history" in kwargs["embed"].title
    assert "**Work**" in kwargs["embed"].description
    assert "view" not in kwargs


@pytest.mark.asyncio
async def test_economy_audit_renders_events_for_admin() -> None:
    bot = _make_bot()
    cog = AdminEconomyCog(bot)  # type: ignore[arg-type]
    settings = SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )
    admin_user = SimpleNamespace(
        id=1,
        display_name="Owner",
        bot=False,
        roles=[],
    )
    interaction = SimpleNamespace(
        user=admin_user,
        guild_id=1,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    sample = [
        _audit(
            "currency_created",
            actor_user_id=1,
            subject_user_id=20,
            details={"amount": 500, "destination": "cash", "authority": "guild_owner"},
        )
    ]

    with (
        patch("shadow_bot.cogs.admin.economy.get_settings", AsyncMock(return_value=settings)),
        patch(
            "shadow_bot.cogs.admin.history_db.list_audit_events",
            AsyncMock(return_value=(sample, 1)),
        ),
    ):
        await cog.audit.callback(cog, interaction)

    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert kwargs["embed"].title == "Economy audit log"
    assert "**Currency created**" in kwargs["embed"].description
